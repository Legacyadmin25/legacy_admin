from django.urls import path
from . import views
from . import views_quoting

app_name = 'branches'

urlpatterns = [
    # Branch Setup
    path('setup/', views.branch_setup, name='branch_setup'),  # For creating/editing branches

    # Branch List (Display all branches)
    path('list/', views.branch_list, name='branch_list'),

    # Branch Edit (Edit a branch)
    path('<int:branch_id>/edit/', views.branch_edit, name='branch_edit'),

    # Branch Details (Display specific branch information)
    path('<int:branch_id>/', views.branch_detail, name='branch_detail'),

    # Scheme self-onboarding links (feature-flagged in view)
    path(
        '<int:branch_id>/scheme-onboarding-links/create/',
        views.branch_create_scheme_onboarding_link,
        name='create_scheme_onboarding_link',
    ),

    # Branch Deletion (Delete a branch after confirmation)
    path('<int:branch_id>/delete/', views.branch_delete, name='branch_delete'),

    # Branch Book Quoting (auto-purged after 90 days unless taken up)
    path('quotes/', views_quoting.quote_list, name='quote_list'),
    path('quotes/new/', views_quoting.quote_create, name='quote_create'),
    path('quotes/template/', views_quoting.quote_template_download, name='quote_template'),
    path('quotes/<int:quote_id>/', views_quoting.quote_detail, name='quote_detail'),
    path('quotes/<int:quote_id>/recalculate/', views_quoting.quote_recalculate, name='quote_recalculate'),
    path('quotes/<int:quote_id>/status/', views_quoting.quote_update_status, name='quote_update_status'),
    path('quotes/<int:quote_id>/delete/', views_quoting.quote_delete, name='quote_delete'),
    path('quotes/<int:quote_id>/export/', views_quoting.quote_export_excel, name='quote_export_excel'),
]
