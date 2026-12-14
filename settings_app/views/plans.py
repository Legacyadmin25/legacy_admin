# settings_app/views/plans.py

import csv
import json
import logging
from copy import deepcopy
from urllib.parse import urlencode
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.mixins import LoginRequiredMixin
from django.views import View
from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from django.forms import forms
from django.core.exceptions import PermissionDenied
from django.core.paginator import EmptyPage, PageNotAnInteger
from django.urls import reverse
from config.permissions import get_user_schemes, user_has_role
from schemes.models import Plan as SchemePlan, Scheme
from schemes.services_plan_catalog import (
    get_central_catalog_plans,
    get_plan_rules_payload,
    resolve_plan_by_code,
)
from settings_app.models import PlanMemberTier, Underwriter
from settings_app.forms import PlanForm, PlanImportForm, PlanMemberTierFormSet
from decimal import Decimal
from django.http import HttpResponse, JsonResponse
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.utils import timezone
from django.views.generic import ListView
from django.utils.decorators import method_decorator

# Set up logging
logger = logging.getLogger(__name__)
from settings_app.utils.openai_helper import suggest_tiers_from_description, format_suggested_tiers

from django.views.generic import ListView
from schemes.models import Plan

def _can_manage_plans(user):
    """Only Executive (Superuser/Administrator) and Branch Owners may create/edit/import plans."""
    return user.is_superuser or user_has_role(user, 'Administrator', 'Branch Owner')


def _require_plan_management_access(user, scheme=None):
    if not _can_manage_plans(user):
        raise PermissionDenied('Only Branch Owners and Administrators can create or manage plans.')
    if scheme is not None and not (user.is_superuser or user_has_role(user, 'Administrator')):
        if not getattr(user, 'branch_id', None) or scheme.branch_id != user.branch_id:
            raise PermissionDenied('You can only manage plans for schemes within your own branch.')


def _plan_list_redirect_url(scheme_id=None, page=None, q=None):
    base_url = reverse('settings:plan')
    params = {}
    if scheme_id:
        params['scheme'] = str(scheme_id)
    if q:
        params['q'] = str(q).strip()
    if page and str(page).isdigit() and int(page) > 1:
        params['page'] = str(page)
    return f"{base_url}?{urlencode(params)}" if params else base_url


class PlanListView(LoginRequiredMixin, ListView):
    model = Plan
    template_name = 'settings_app/plan_list.html'
    context_object_name = 'plans'
    paginate_by = 25

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            _require_plan_management_access(request.user)
        return super().dispatch(request, *args, **kwargs)

    def paginate_queryset(self, queryset, page_size):
        paginator = self.get_paginator(
            queryset, page_size, orphans=self.get_paginate_orphans(),
            allow_empty_first_page=self.get_allow_empty(),
        )
        page_kwarg = self.page_kwarg
        page = self.kwargs.get(page_kwarg) or self.request.GET.get(page_kwarg) or 1
        try:
            page_number = int(page)
        except (TypeError, ValueError):
            page_number = 1
        try:
            page_obj = paginator.page(page_number)
        except PageNotAnInteger:
            page_obj = paginator.page(1)
        except EmptyPage:
            page_obj = paginator.page(paginator.num_pages)
        return (paginator, page_obj, page_obj.object_list, page_obj.has_other_pages())

    def get_queryset(self):
        accessible_schemes = get_user_schemes(self.request.user)
        queryset = super().get_queryset().select_related('scheme').filter(scheme__in=accessible_schemes)
        selected_scheme = self.request.GET.get('scheme')
        if selected_scheme:
            queryset = queryset.filter(scheme_id=selected_scheme)
            q = (self.request.GET.get('q') or '').strip()
            if q:
                queryset = queryset.filter(
                    Q(name__icontains=q) | Q(template_code__icontains=q) | Q(underwriter__icontains=q)
                )
        else:
            queryset = queryset.none()
        return queryset.order_by('name')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        accessible_schemes = get_user_schemes(self.request.user).order_by('name')
        scoped_plans = Plan.objects.filter(scheme__in=accessible_schemes)
        context['active_plans_count'] = scoped_plans.filter(is_active=True).count()
        context['total_plans'] = scoped_plans.count()
        context['schemes'] = accessible_schemes
        context['selected_scheme'] = self.request.GET.get('scheme', '')
        context['search_query'] = (self.request.GET.get('q') or '').strip()
        return context

# [Previous functions and classes remain the same until PlanCreateView]

def _plan_pricing_permissions(user):
    can_see_net_risk = user.is_superuser or user_has_role(user, 'Administrator', 'Finance Officer', 'Compliance Auditor')
    can_see_binder = can_see_net_risk or user_has_role(user, 'Branch Owner')
    policy_fields = ['main_cover', 'main_uw_cover']
    if can_see_net_risk:
        policy_fields.append('main_uw_premium')
    if can_see_binder:
        policy_fields.append('binder_rate')
    policy_fields.extend(['wholesale_rate', 'main_premium', 'main_age_from', 'main_age_to', 'waiting_period', 'lapse_period'])
    return {
        'can_see_net_risk': can_see_net_risk,
        'can_see_binder': can_see_binder,
        'policy_fields': policy_fields,
    }


class PlanCreateView(LoginRequiredMixin, View):
    """View for creating a new plan with member tiers and 4-tier pricing ladder (Branch Owner & above)"""

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            _require_plan_management_access(request.user)
        return super().dispatch(request, *args, **kwargs)
    
    def get(self, request):
        initial_data = {
            'main_cover': 0,
            'main_premium': 0,
            'binder_rate': 0,
            'wholesale_rate': 0,
            'main_age_from': 0,
            'main_age_to': 99,
            'waiting_period': 6,  # Default waiting period
            'lapse_period': 2,    # Default lapse period
            'admin_fee': 0,
            'cash_payout': 0,
            'agent_commission': 0,
            'office_fee': 0,
            'scheme_fee': 0,
            'manager_fee': 0,
            'loyalty_programme': 0,
            'other_fees': 0,
            'is_active': True
        }
        selected_scheme = request.GET.get('scheme')
        if selected_scheme:
            initial_data['scheme'] = selected_scheme

        perms = _plan_pricing_permissions(request.user)
        form = PlanForm(initial=initial_data, user=request.user)
        
        # Initialize the formset with the prefix
        formset = PlanMemberTierFormSet(
            queryset=PlanMemberTier.objects.none(),
            prefix='tiers'
        )
        
        return render(request, 'settings_app/plan_form.html', {
            'form': form,
            'formset': formset,
            'empty_form': formset.empty_form,
            'can_see_net_risk': perms['can_see_net_risk'],
            'can_see_binder': perms['can_see_binder'],
            'central_plan_codes': get_central_catalog_plans(user=request.user)[:100],
            'plan_info_fields': ['template_code', 'plan_type_group', 'name','description','policy_type','scheme','underwriter'],
            'policy_fields': perms['policy_fields'],
            'fee_fields': ['admin_fee','cash_payout','agent_commission','office_fee','scheme_fee','manager_fee','loyalty_programme','other_fees'],
            'other_fields': ['is_active', 'is_master_template'],
            'section_fields': [
                ("Plan Information", ['template_code', 'name','description','policy_type','scheme','underwriter']),
                ("Policy Details", perms['policy_fields'] + ['max_dependents']),
                ("Member Allowances", ['spouses_allowed','children_allowed','extended_allowed']),
                ("Fee Distribution", ['admin_fee','cash_payout','agent_commission','office_fee','scheme_fee','manager_fee','loyalty_programme','other_fees']),
                ("Other Settings", ['is_active','is_diy_visible','is_master_template']),
            ],
        })
    
    def post(self, request):
        perms = _plan_pricing_permissions(request.user)
        form = PlanForm(request.POST, request.FILES, user=request.user)
        formset = PlanMemberTierFormSet(request.POST, prefix='tiers')
        
        is_htmx = request.headers.get('HX-Request') == 'true'
        
        if form.is_valid() and formset.is_valid():
            try:
                plan = form.save()
                tiers = formset.save(commit=False)
                for tier in tiers:
                    tier.plan = plan
                    tier.save()
                formset.save_m2m()
                
                messages.success(request, 'Plan created successfully!')
                redirect_url = _plan_list_redirect_url(scheme_id=plan.scheme_id)

                if is_htmx:
                    response = HttpResponse(status=200)
                    response['HX-Redirect'] = redirect_url
                    return response
                else:
                    return redirect(redirect_url)
            except Exception as e:
                messages.error(request, f'Error saving plan: {str(e)}')
                if is_htmx:
                    return render(request, 'settings_app/plan_form.html', {
                        'form': form,
                        'formset': formset,
                        'empty_form': formset.empty_form,
                        'plan_info_fields': ['name','description','policy_type','scheme','underwriter'],
                        'policy_fields': ['main_cover','main_premium','main_uw_cover','main_uw_premium','main_age_from','main_age_to','waiting_period','lapse_period'],
                        'fee_fields': ['admin_fee','cash_payout','agent_commission','office_fee','scheme_fee','manager_fee','loyalty_programme','other_fees'],
                        'other_fields': ['is_active'],
                        'section_fields': [
                            ("Plan Information", ['name','description','policy_type','scheme','underwriter','code']),
                            ("Policy Details", ['main_cover','main_premium','main_uw_cover','main_uw_premium','main_age_from','main_age_to','waiting_period','lapse_period','max_dependents']),
                            ("Member Allowances", ['spouses_allowed','children_allowed','extended_allowed']),
                            ("Fee Distribution", ['admin_fee','cash_payout','agent_commission','office_fee','scheme_fee','manager_fee','loyalty_programme','other_fees']),
                            ("Other Settings", ['is_active','is_diy_visible']),
                        ],
                    }, status=422) # Unprocessable Entity status for validation errors
        
        # If invalid, re-render the form with errors
        context = {
            'form': form,
            'formset': formset,
            'empty_form': formset.empty_form,
            'plan_info_fields': ['name','description','policy_type','scheme','underwriter'],
            'policy_fields': ['main_cover','main_premium','main_uw_cover','main_uw_premium','main_age_from','main_age_to','waiting_period','lapse_period'],
            'fee_fields': ['admin_fee','cash_payout','agent_commission','office_fee','scheme_fee','manager_fee','loyalty_programme','other_fees'],
            'other_fields': ['is_active'],
            'section_fields': [
                ("Plan Information", ['name','description','policy_type','scheme','underwriter','code']),
                ("Policy Details", ['main_cover','main_premium','main_uw_cover','main_uw_premium','main_age_from','main_age_to','waiting_period','lapse_period','max_dependents']),
                ("Member Allowances", ['spouses_allowed','children_allowed','extended_allowed']),
                ("Fee Distribution", ['admin_fee','cash_payout','agent_commission','office_fee','scheme_fee','manager_fee','loyalty_programme','other_fees']),
                ("Other Settings", ['is_active','is_diy_visible']),
            ],
            'form_errors': True,
        }
        
        if is_htmx:
            return render(request, 'settings_app/plan_form.html', context, status=422)
        else:
            return render(request, 'settings_app/plan_form.html', context)

@login_required
def lookup_plan_by_code(request):
    """
    Central Plan Code AJAX lookup endpoint.
    Supports exact `plan_id` or `code` + optional `underwriter`, enforcing strict
    per-branch isolation and role-gated pricing confidentiality.
    """
    plan_id_raw = (request.GET.get('plan_id') or '').strip()
    plan_id = int(plan_id_raw) if plan_id_raw.isdigit() else None
    code = (request.GET.get('code') or '').strip().upper()
    underwriter = (request.GET.get('underwriter') or '').strip()

    if not plan_id and not code:
        return JsonResponse({'status': 'error', 'message': 'Please enter a Plan Code or select a master plan.'}, status=400)

    user = request.user
    branch = getattr(user, 'branch', None) if not (user.is_superuser or user_has_role(user, 'Administrator')) else None
    prefer_master = request.GET.get('prefer_master', '1') != '0'

    try:
        plan = resolve_plan_by_code(
            plan_code=code,
            branch=branch,
            underwriter=underwriter,
            prefer_master=prefer_master,
            master_plan_id=plan_id,
            user=user,
        )
    except PermissionDenied:
        return JsonResponse({'status': 'forbidden', 'message': 'You do not have access to this branch master plan.'}, status=403)

    if not plan:
        return JsonResponse(
            {'status': 'not_found', 'message': f'No accessible plan found for Plan Code "{code or plan_id}".'},
            status=404,
        )

    return JsonResponse({
        'status': 'success',
        'plan': get_plan_rules_payload(plan, user=user),
    })


def get_underwriter_for_plan(request):
    """AJAX endpoint to get underwriter details for a plan"""
    if request.method == 'GET' and request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        plan_id = request.GET.get('plan_id')
        try:
            plan = Plan.objects.get(id=plan_id)
            underwriter = plan.underwriter
            if underwriter:
                return JsonResponse({
                    'status': 'success',
                    'underwriter_id': underwriter.id,
                    'underwriter_name': str(underwriter),
                })
            return JsonResponse({'status': 'not_found'}, status=404)
        except (Plan.DoesNotExist, ValueError):
            return JsonResponse({'status': 'error', 'message': 'Plan not found'}, status=404)
    return JsonResponse({'status': 'error', 'message': 'Invalid request'}, status=400)

class PlanUpdateView(LoginRequiredMixin, View):
    def get(self, request, pk):
        plan = get_object_or_404(Plan, pk=pk)
        _require_plan_management_access(request.user, scheme=plan.scheme)
        perms = _plan_pricing_permissions(request.user)
        form = PlanForm(instance=plan, user=request.user)
        formset = PlanMemberTierFormSet(queryset=PlanMemberTier.objects.filter(plan=plan), prefix='tiers')
        return render(request, 'settings_app/plan_form.html', {
            'form': form,
            'formset': formset,
            'edit_mode': True,
            'can_see_net_risk': perms['can_see_net_risk'],
            'can_see_binder': perms['can_see_binder'],
            'central_plan_codes': get_central_catalog_plans(user=request.user)[:100],
            'plan_info_fields': ['template_code', 'plan_type_group', 'name','description','policy_type','scheme','underwriter'],
            'policy_fields': perms['policy_fields'],
            'fee_fields': ['admin_fee','cash_payout','agent_commission','office_fee','scheme_fee','manager_fee','loyalty_programme','other_fees'],
            'other_fields': ['is_active', 'is_master_template'],
            'section_fields': [
                ("Plan Information", ['template_code', 'name','description','policy_type','scheme','underwriter']),
                ("Policy Details", perms['policy_fields'] + ['max_dependents']),
                ("Member Allowances", ['spouses_allowed','children_allowed','extended_allowed']),
                ("Fee Distribution", ['admin_fee','cash_payout','agent_commission','office_fee','scheme_fee','manager_fee','loyalty_programme','other_fees']),
                ("Other Settings", ['is_active','is_diy_visible','is_master_template']),
            ],
        })

    def post(self, request, pk):
        plan = get_object_or_404(Plan, pk=pk)
        _require_plan_management_access(request.user, scheme=plan.scheme)
        perms = _plan_pricing_permissions(request.user)
        form = PlanForm(request.POST, request.FILES, instance=plan, user=request.user)
        formset = PlanMemberTierFormSet(request.POST, queryset=PlanMemberTier.objects.filter(plan=plan), prefix='tiers')
        
        is_htmx = request.headers.get('HX-Request') == 'true'
        
        if form.is_valid() and formset.is_valid():
            try:
                with transaction.atomic():
                    form.save()
                    formset.save()
                    messages.success(request, 'Plan updated successfully!')
                    redirect_url = _plan_list_redirect_url(scheme_id=plan.scheme_id)

                    if is_htmx:
                        response = HttpResponse(status=200)
                        response['HX-Redirect'] = redirect_url
                        return response
                    else:
                        return redirect(redirect_url)
            except Exception as e:
                messages.error(request, f'Error updating plan: {str(e)}')
                if is_htmx:
                    return render(request, 'settings_app/plan_form.html', {
                        'form': form,
                        'formset': formset,
                        'edit_mode': True,
                        'plan_info_fields': ['name','description','policy_type','scheme','underwriter'],
                        'policy_fields': ['main_cover','main_premium','main_uw_cover','main_uw_premium','main_age_from','main_age_to','waiting_period','lapse_period'],
                        'fee_fields': ['admin_fee','cash_payout','agent_commission','office_fee','scheme_fee','manager_fee','loyalty_programme','other_fees'],
                        'other_fields': ['is_active'],
                        'section_fields': [
                            ("Plan Information", ['name','description','policy_type','scheme','underwriter','code']),
                            ("Policy Details", ['main_cover','main_premium','main_uw_cover','main_uw_premium','main_age_from','main_age_to','waiting_period','lapse_period','max_dependents']),
                            ("Member Allowances", ['spouses_allowed','children_allowed','extended_allowed']),
                            ("Fee Distribution", ['admin_fee','cash_payout','agent_commission','office_fee','scheme_fee','manager_fee','loyalty_programme','other_fees']),
                            ("Other Settings", ['is_active','is_diy_visible']),
                        ],
                    }, status=422) # Unprocessable Entity status for validation errors
        
        # If invalid, re-render the form with errors
        context = {
            'form': form,
            'formset': formset,
            'edit_mode': True,
            'form_errors': True,
            'plan_info_fields': ['name','description','policy_type','scheme','underwriter'],
            'policy_fields': ['main_cover','main_premium','main_uw_cover','main_uw_premium','main_age_from','main_age_to','waiting_period','lapse_period'],
            'fee_fields': ['admin_fee','cash_payout','agent_commission','office_fee','scheme_fee','manager_fee','loyalty_programme','other_fees'],
            'other_fields': ['is_active'],
            'section_fields': [
                ("Plan Information", ['name','description','policy_type','scheme','underwriter','code']),
                ("Policy Details", ['main_cover','main_premium','main_uw_cover','main_uw_premium','main_age_from','main_age_to','waiting_period','lapse_period','max_dependents']),
                ("Member Allowances", ['spouses_allowed','children_allowed','extended_allowed']),
                ("Fee Distribution", ['admin_fee','cash_payout','agent_commission','office_fee','scheme_fee','manager_fee','loyalty_programme','other_fees']),
                ("Other Settings", ['is_active','is_diy_visible']),
            ],
        }
        
        if is_htmx:
            return render(request, 'settings_app/plan_form.html', context, status=422)
        else:
            return render(request, 'settings_app/plan_form.html', context)

@login_required
def plan_deactivate(request, pk):
    """Simple view to deactivate a plan (Branch Owner & above)"""
    plan = get_object_or_404(Plan, pk=pk)
    _require_plan_management_access(request.user, scheme=plan.scheme)
    plan.is_active = False
    plan.save()
    messages.success(request, f'Plan "{plan.name}" has been deactivated.')
    return redirect(_plan_list_redirect_url(
        scheme_id=plan.scheme_id,
        page=request.GET.get('page'),
        q=request.GET.get('q'),
    ))


@login_required
def clone_plan(request, pk):
    """Clone an existing plan including 4-tier rates and tiers (Branch Owner & above)"""
    source_plan = get_object_or_404(Plan, pk=pk)
    _require_plan_management_access(request.user, scheme=source_plan.scheme)
    
    new_plan = Plan.objects.create(
        name=f"Copy of {source_plan.name}",
        description=source_plan.description,
        policy_type=source_plan.policy_type,
        scheme=source_plan.scheme,
        underwriter=source_plan.underwriter,
        main_cover=source_plan.main_cover,
        main_premium=source_plan.main_premium,
        main_uw_cover=source_plan.main_uw_cover,
        main_uw_premium=source_plan.main_uw_premium,
        binder_rate=source_plan.binder_rate,
        wholesale_rate=source_plan.wholesale_rate,
        main_age_from=source_plan.main_age_from,
        main_age_to=source_plan.main_age_to,
        waiting_period=source_plan.waiting_period,
        lapse_period=source_plan.lapse_period,
        spouses_allowed=source_plan.spouses_allowed,
        children_allowed=source_plan.children_allowed,
        extended_allowed=source_plan.extended_allowed,
        admin_fee=source_plan.admin_fee,
        cash_payout=source_plan.cash_payout,
        agent_commission=source_plan.agent_commission,
        office_fee=source_plan.office_fee,
        scheme_fee=source_plan.scheme_fee,
        manager_fee=source_plan.manager_fee,
        loyalty_programme=source_plan.loyalty_programme,
        other_fees=source_plan.other_fees,
        premium=source_plan.main_premium,
        min_age=source_plan.main_age_from,
        max_age=source_plan.main_age_to,
        is_active=True,
        is_diy_visible=source_plan.is_diy_visible
    )
    
    for tier in PlanMemberTier.objects.filter(plan=source_plan):
        PlanMemberTier.objects.create(
            plan=new_plan,
            user_type=tier.user_type,
            age_from=tier.age_from,
            age_to=tier.age_to,
            cover=tier.cover,
            premium=tier.premium,
            underwriter_cover=tier.underwriter_cover,
            underwriter_premium=tier.underwriter_premium,
            binder_rate=tier.binder_rate,
            wholesale_rate=tier.wholesale_rate,
            extended_commission=tier.extended_commission
        )
    
    messages.success(request, f'Plan "{source_plan.name}" has been cloned.')
    return redirect(_plan_list_redirect_url(
        scheme_id=source_plan.scheme_id,
        page=request.GET.get('page'),
        q=request.GET.get('q'),
    ))


@login_required
def export_plans_csv(request):
    """Export scoped plans to CSV format (hides Net Risk Rate from non-Executive users)"""
    _require_plan_management_access(request.user)
    can_see_net_risk = request.user.is_superuser or user_has_role(request.user, 'Administrator', 'Finance Officer')
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="plans_export.csv"'

    writer = csv.writer(response)
    headers = [
        'name', 'description', 'policy_type', 'scheme', 'underwriter',
        'main_cover', 'main_uw_cover',
    ]
    if can_see_net_risk:
        headers.append('main_uw_premium')
    headers.extend([
        'binder_rate', 'wholesale_rate', 'main_premium',
        'main_age_from', 'main_age_to', 'waiting_period', 'lapse_period',
        'spouses_allowed', 'children_allowed', 'extended_allowed',
        'admin_fee', 'cash_payout', 'agent_commission', 'office_fee',
        'scheme_fee', 'manager_fee', 'loyalty_programme', 'other_fees',
        'is_active',
    ])
    writer.writerow(headers)

    accessible_schemes = get_user_schemes(request.user)
    plans = Plan.objects.filter(scheme__in=accessible_schemes).select_related('scheme')
    for plan in plans:
        row = [
            plan.name, plan.description, plan.policy_type,
            plan.scheme.name if plan.scheme else '',
            plan.underwriter or '',
            plan.main_cover, plan.main_uw_cover,
        ]
        if can_see_net_risk:
            row.append(plan.main_uw_premium)
        row.extend([
            plan.binder_rate, plan.wholesale_rate, plan.main_premium,
            plan.main_age_from, plan.main_age_to,
            plan.waiting_period, plan.lapse_period,
            plan.spouses_allowed, plan.children_allowed, plan.extended_allowed,
            plan.admin_fee, plan.cash_payout, plan.agent_commission,
            plan.office_fee, plan.scheme_fee, plan.manager_fee,
            plan.loyalty_programme, plan.other_fees,
            'Yes' if plan.is_active else 'No',
        ])
        writer.writerow(row)

    return response


@login_required
def plan_template_download(request):
    """Provide a template CSV for plan imports (Branch Owner & above)"""
    _require_plan_management_access(request.user)
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="plan_import_template.csv"'

    writer = csv.writer(response)
    writer.writerow([
        'name', 'description', 'policy_type', 'underwriter',
        'main_cover', 'main_uw_cover', 'main_uw_premium', 'binder_rate', 'wholesale_rate', 'main_premium',
        'main_age_from', 'main_age_to', 'waiting_period', 'lapse_period',
        'spouses_allowed', 'children_allowed', 'extended_allowed',
        'admin_fee', 'cash_payout', 'agent_commission', 'office_fee',
        'scheme_fee', 'manager_fee', 'loyalty_programme', 'other_fees',
        'is_active',
    ])
    writer.writerow([
        'Sample Plan', 'This is a sample plan', 'service', 'Sample Underwriter',
        '30000', '30000', '65', '85', '120', '180', '18', '65', '6', '2',
        '1', '4', '0', '10', '0', '20', '25', '0', '0', '0', '0', 'Yes',
    ])
    return response


@login_required
def plan_import(request):
    """Import plans from a CSV file (restricted to Branch Owners and Administrators)"""
    _require_plan_management_access(request.user)
    valid_policy_types = {choice[0] for choice in Plan.POLICY_TYPE_CHOICES}
    can_set_net_risk = request.user.is_superuser or user_has_role(request.user, 'Administrator')

    if request.method == 'POST':
        form = PlanImportForm(request.POST, request.FILES)
        if form.is_valid():
            scheme = form.cleaned_data['scheme']
            _require_plan_management_access(request.user, scheme=scheme)
            csv_file = request.FILES['file']
            
            if not csv_file.name.endswith('.csv'):
                messages.error(request, 'Please upload a CSV file.')
                return redirect('settings:plan_import')
            
            decoded_file = csv_file.read().decode('utf-8-sig').splitlines()
            reader = csv.DictReader(decoded_file)
            
            plans_created = 0
            errors = []
            
            for i, row in enumerate(reader, start=1):
                try:
                    raw_policy_type = (row.get('policy_type') or 'service').strip().lower()
                    policy_type = raw_policy_type if raw_policy_type in valid_policy_types else 'service'
                    main_premium = Decimal(row.get('main_premium', 0) or 0)
                    main_age_from = int(row.get('main_age_from', 0) or 0)
                    main_age_to = int(row.get('main_age_to', 99) or 99)

                    plan = Plan(
                        scheme=scheme,
                        name=row.get('name', f'Imported Plan {i}'),
                        description=row.get('description', ''),
                        policy_type=policy_type,
                        underwriter=(row.get('underwriter') or '').strip(),
                        main_cover=Decimal(row.get('main_cover', 0) or 0),
                        main_premium=main_premium,
                        main_uw_cover=Decimal(row.get('main_uw_cover', 0) or 0),
                        main_uw_premium=Decimal(row.get('main_uw_premium', 0) or 0) if can_set_net_risk else Decimal('0.00'),
                        binder_rate=Decimal(row.get('binder_rate', 0) or 0),
                        wholesale_rate=Decimal(row.get('wholesale_rate', 0) or 0),
                        main_age_from=main_age_from,
                        main_age_to=main_age_to,
                        waiting_period=int(row.get('waiting_period', 6) or 6),
                        lapse_period=int(row.get('lapse_period', 2) or 2),
                        spouses_allowed=int(row.get('spouses_allowed', 0) or 0),
                        children_allowed=int(row.get('children_allowed', 0) or 0),
                        extended_allowed=int(row.get('extended_allowed', 0) or 0),
                        admin_fee=Decimal(row.get('admin_fee', 0) or 0),
                        cash_payout=Decimal(row.get('cash_payout', 0) or 0),
                        agent_commission=Decimal(row.get('agent_commission', 0) or 0),
                        office_fee=Decimal(row.get('office_fee', 0) or 0),
                        scheme_fee=Decimal(row.get('scheme_fee', 0) or 0),
                        manager_fee=Decimal(row.get('manager_fee', 0) or 0),
                        loyalty_programme=Decimal(row.get('loyalty_programme', 0) or 0),
                        other_fees=Decimal(row.get('other_fees', 0) or 0),
                        premium=main_premium,
                        min_age=main_age_from,
                        max_age=main_age_to,
                        is_active=row.get('is_active', 'Yes').lower() in ['yes', 'true', '1']
                    )

                    plan.save()
                    plans_created += 1
                    
                except Exception as e:
                    errors.append(f"Row {i}: {str(e)}")
            
            # Show results
            if plans_created > 0:
                messages.success(request, f'{plans_created} plans were successfully imported.')
            
            if errors:
                messages.warning(request, f'{len(errors)} rows had errors: ' + ', '.join(errors[:5]) + 
                               ('...' if len(errors) > 5 else ''))
            
            return redirect(_plan_list_redirect_url(scheme_id=scheme.pk))
    else:
        form = PlanImportForm()
        form.fields['scheme'].queryset = get_user_schemes(request.user).order_by('name')
    
    return render(request, 'settings_app/plan_import.html', {
        'form': form
    })


@login_required
def plan_delete(request, pk):
    """Delete a plan (Branch Owner & above) and stay on the selected scheme filter."""
    plan = get_object_or_404(Plan, pk=pk)
    _require_plan_management_access(request.user, scheme=plan.scheme)
    name = plan.name
    scheme_id = request.GET.get('scheme') or request.POST.get('scheme') or plan.scheme_id
    page = request.GET.get('page') or request.POST.get('page')
    q = request.GET.get('q') or request.POST.get('q')
    try:
        plan.delete()
        messages.success(request, f'Plan "{name}" has been deleted.')
    except ProtectedError:
        messages.error(
            request,
            f'Cannot delete plan "{name}" because it is linked to existing policies. Deactivate it instead.',
        )
    return redirect(_plan_list_redirect_url(scheme_id=scheme_id, page=page, q=q))


@login_required
@require_POST
def plan_bulk_delete(request):
    """Bulk-delete selected plans within the user's branch scope and stay on the same scheme/search/page."""
    _require_plan_management_access(request.user)
    scheme_id = (request.POST.get('scheme') or '').strip()
    page = (request.POST.get('page') or '').strip()
    q = (request.POST.get('q') or '').strip()

    plan_ids = []
    for raw_id in request.POST.getlist('plan_ids'):
        if str(raw_id).isdigit():
            plan_ids.append(int(raw_id))

    redirect_url = _plan_list_redirect_url(scheme_id=scheme_id, page=page, q=q)
    if not plan_ids:
        messages.warning(request, 'Please select at least one plan to delete.')
        return redirect(redirect_url)

    accessible_schemes = get_user_schemes(request.user)
    plans_qs = Plan.objects.select_related('scheme').filter(pk__in=plan_ids, scheme__in=accessible_schemes)

    deleted_count = 0
    protected_names = []
    for plan in plans_qs:
        _require_plan_management_access(request.user, scheme=plan.scheme)
        if not scheme_id and plan.scheme_id:
            scheme_id = str(plan.scheme_id)
        try:
            plan.delete()
            deleted_count += 1
        except ProtectedError:
            protected_names.append(plan.name)

    redirect_url = _plan_list_redirect_url(scheme_id=scheme_id, page=page, q=q)
    if deleted_count:
        messages.success(request, f'{deleted_count} plan(s) permanently deleted.')
    if protected_names:
        preview = ', '.join(protected_names[:5]) + ('...' if len(protected_names) > 5 else '')
        messages.warning(
            request,
            f'Skipped {len(protected_names)} plan(s) linked to existing policies ({preview}). Deactivate those instead.',
        )
    return redirect(redirect_url)
