from django.urls import path
from schemes.views import (
    SchemeListView, SchemeCreateView,
    SchemeUpdateView, SchemeDeleteView
)
from schemes.views_catalog import (
    bulk_pull_plans_to_scheme_view,
    download_bespoke_products_template_view,
    download_branch_rate_sheet_view,
    download_executive_master_template,
    import_bespoke_products_view,
    import_branch_rate_sheet_view,
    import_executive_master_view,
    plan_catalog_view,
    pull_plan_to_scheme_view,
    sync_plan_from_master_view,
)
from schemes.views_markup import (
    retail_markup_request_list,
    retail_pricing_workspace,
    review_retail_markup_request,
    submit_retail_markup_request,
    toggle_direct_retail_pricing,
    toggle_plan_visibility,
)
from schemes.views_sub_branches import scheme_sub_branches_view
from schemes.views_profile import my_scheme_profile_redirect, scheme_profile_view

app_name = 'schemes'

urlpatterns = [
    path('', SchemeListView.as_view(), name='scheme_list'),
    path('add/', SchemeCreateView.as_view(), name='scheme_create'),
    path('edit/<int:pk>/', SchemeUpdateView.as_view(), name='scheme_edit'),
    path('delete/<int:pk>/', SchemeDeleteView.as_view(), name='scheme_delete'),
    # Central Plan Code Catalog & Rule Pull
    path('plan-catalog/', plan_catalog_view, name='plan_catalog'),
    path('plan-catalog/download-master-template/', download_executive_master_template, name='download_master_template'),
    path('plan-catalog/import-master/', import_executive_master_view, name='import_master_plans'),
    path('plan-catalog/download-branch-sheet/', download_branch_rate_sheet_view, name='download_branch_rate_sheet'),
    path('plan-catalog/import-branch-sheet/', import_branch_rate_sheet_view, name='import_branch_rate_sheet'),
    path('plan-catalog/download-bespoke-template/', download_bespoke_products_template_view, name='download_bespoke_products_template'),
    path('plan-catalog/import-bespoke-products/', import_bespoke_products_view, name='import_bespoke_products'),
    path('plan-catalog/pull/', pull_plan_to_scheme_view, name='pull_plan_to_scheme'),
    path('plan-catalog/bulk-pull/', bulk_pull_plans_to_scheme_view, name='bulk_pull_plans_to_scheme'),
    path('plan-catalog/sync/<int:plan_id>/', sync_plan_from_master_view, name='sync_plan_from_master'),
    # Scheme / Parlour Retail Pricing & Markup Governance
    path('retail-pricing/', retail_pricing_workspace, name='retail_pricing'),
    path('<int:scheme_id>/retail-pricing/', retail_pricing_workspace, name='retail_pricing_scheme'),
    path('<int:scheme_id>/sub-branches/', scheme_sub_branches_view, name='sub_branches'),
    path('my-profile/', my_scheme_profile_redirect, name='my_scheme_profile'),
    path('<int:scheme_id>/profile/', scheme_profile_view, name='scheme_profile'),
    path('<int:scheme_id>/retail-pricing/toggle-direct/', toggle_direct_retail_pricing, name='toggle_direct_retail_pricing'),
    path('<int:scheme_id>/plans/<int:plan_id>/request-retail-markup/', submit_retail_markup_request, name='request_retail_markup'),
    path('<int:scheme_id>/plans/<int:plan_id>/toggle-visibility/', toggle_plan_visibility, name='toggle_plan_visibility'),
    path('markup-requests/', retail_markup_request_list, name='retail_markup_requests'),
    path('markup-requests/<int:pk>/review/', review_retail_markup_request, name='review_retail_markup_request'),
]
