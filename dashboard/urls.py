from django.urls import path
from .views import (
    index,
    branch_dashboard,
    scheme_dashboard,
    export_dashboard_pdf,
    export_dashboard_excel,
    admin_dashboard,
)
from .views_training import training_videos_view
from .views_billing import scheme_billing_hub, download_scheme_invoice_pdf

app_name = 'dashboard'

urlpatterns = [
    path('', index, name='index'),
    path('admin/', admin_dashboard, name='admin_dashboard'),
    path('branch/', branch_dashboard, name='branch_dashboard'),
    path('branch/<int:branch_id>/', branch_dashboard, name='branch_dashboard_detail'),
    path('scheme/<int:scheme_id>/', scheme_dashboard, name='scheme_dashboard'),
    path('export/pdf/', export_dashboard_pdf, name='dashboard_export_pdf'),
    path('export/excel/', export_dashboard_excel, name='dashboard_export_excel'),
    path('training/', training_videos_view, name='training_videos'),
    path('billing/', scheme_billing_hub, name='scheme_billing_hub'),
    path('billing/invoice/<int:invoice_id>/pdf/', download_scheme_invoice_pdf, name='scheme_invoice_pdf'),
]
