from django.urls import path
from . import views

app_name = 'reports'

urlpatterns = [
    path('', views.generate_report, name='report_hub'),
    path('all_members_report/', views.all_members_report, name='all_members_report'),
    path('all-members-report/', views.all_members_report),
    path('payment_allocation_report/', views.payment_allocation_report, name='payment_allocation_report'),
    path('payment-allocation-report/', views.payment_allocation_report),
    path('amendments_report/', views.amendments_report, name='amendments_report'),
    path('amendments-report/', views.amendments_report),
    path('insurer_bordereau/', views.insurer_bordereau_report, name='insurer_bordereau_report'),
    path('insurer-bordereau/', views.insurer_bordereau_report),
    path('reconciliation_summary/', views.reconciliation_summary_report, name='reconciliation_summary_report'),
    path('reconciliation-summary/', views.reconciliation_summary_report),
    path('generate_report/', views.generate_report, name='generate_report'),
]