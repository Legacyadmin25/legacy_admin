"""
Context processors for the accounts app.

This module provides context processors that add useful variables to the template context.
"""

from django.conf import settings as django_settings

from config.permissions import (
    can_use_ai_branch_import,
    can_use_branch_quoting,
    can_view_all_members_report,
    can_view_amendments_report,
    can_view_bordereau_report,
    can_view_payment_allocation_report,
    can_view_reconciliation_report,
    get_primary_group,
    get_user_permissions,
    has_permission,
    is_read_only_user,
    user_has_role,
)


def user_permissions(request):
    """
    Add the current user's permissions to the template context.
    """
    if not hasattr(request, 'user') or not request.user.is_authenticated:
        return {}

    user = request.user
    primary_role = get_primary_group(user)
    user_perms = get_user_permissions(user)
    is_admin = user.is_superuser or user_has_role(user, 'Administrator', 'Superuser')

    return {
        'user_permissions': user_perms,
        'user_primary_role': primary_role,
        'is_admin': is_admin,
        'is_branch_owner': user_has_role(user, 'Branch Owner'),
        'is_scheme_manager': user_has_role(user, 'Scheme Manager'),
        'is_agent': user_has_role(user, 'Agent'),
        'is_read_only': is_read_only_user(user),
        'can_manage_users': has_permission(user, 'manage_users'),
        'can_manage_roles': is_admin,
        'can_manage_policies': has_permission(user, 'manage_policies'),
        'can_manage_payments': has_permission(user, 'manage_payments'),
        'can_manage_claims': has_permission(user, 'manage_claims') or user_has_role(user, 'Branch Owner'),
        'can_manage_schemes': has_permission(user, 'manage_schemes'),
        'can_manage_retail_pricing': is_admin or user_has_role(user, 'Branch Owner', 'Scheme Manager'),
        'can_view_plan_catalog': is_admin or user_has_role(user, 'Branch Owner', 'Finance Officer', 'Compliance Auditor'),
        'can_manage_branches': has_permission(user, 'manage_branches'),
        'can_manage_agents': has_permission(user, 'manage_agents'),
        'can_manage_settings': has_permission(user, 'manage_settings'),
        'can_view_reports': has_permission(user, 'view_reports'),
        'can_use_ai_branch_import': can_use_ai_branch_import(user),
        'can_use_branch_quoting': can_use_branch_quoting(user),
        'can_view_all_members_report': can_view_all_members_report(user),
        'can_view_all_members_branch_report': can_view_all_members_report(user, 'branch'),
        'can_view_all_members_scheme_report': can_view_all_members_report(user, 'scheme'),
        'can_view_payment_admin_report': can_view_payment_allocation_report(user, 'admin'),
        'can_view_payment_scheme_report': can_view_payment_allocation_report(user, 'scheme'),
        'can_view_amendments_report': can_view_amendments_report(user),
        'can_view_bordereau_report': can_view_bordereau_report(user),
        'can_view_reconciliation_report': can_view_reconciliation_report(user),
        # Feature flags exposed to templates
        'feature_scheme_self_onboarding': django_settings.FEATURE_FLAGS.get('SCHEME_SELF_ONBOARDING', False),
        'feature_easypay': django_settings.FEATURE_FLAGS.get('EASYPAY_INTEGRATION', False),
    }
