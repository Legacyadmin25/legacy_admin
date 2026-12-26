from django.urls import path
from . import views
from . import views_detail
from . import views_import
from . import views_logs
from . import views_outstanding
from . import views_paid_policies
from . import views_payfast

app_name = 'payments'

urlpatterns = [
    # Payment capture and search
    path('',                      views.policy_payment,              name='policy_payment'),
    path('list/',                 views.payment_list,               name='payment_list'),
    path('history/',              views.payment_history,            name='payment_history'),
    path('outstanding/',          views_outstanding.outstanding_policies, name='outstanding_policies'),
    path('outstanding/send-reminder/', views_outstanding.send_outstanding_reminder, name='send_outstanding_reminder'),
    path('outstanding/mark-lapsed/', views_outstanding.mark_policies_lapsed, name='mark_policies_lapsed'),
    path('unpaid/',               views.unpaid_policies,            name='unpaid_policies'),
    
    # Payment detail, reversal, receipts, update, delete
    path('<int:pk>/',                views_detail.payment_detail,       name='detail'),
    path('<int:pk>/reverse/',        views_detail.reverse_payment,      name='reverse_payment'),
    path('<int:pk>/receipt/pdf/',    views_detail.download_receipt_pdf, name='receipt_pdf'),
    path('<int:pk>/receipt/email/',  views_detail.email_receipt_pdf,    name='receipt_email'),
    path('<int:pk>/update/',         views_detail.PaymentUpdateView.as_view(), name='update'),
    path('<int:pk>/delete/',         views_detail.PaymentDeleteView.as_view(), name='delete'),
    path('detail/<int:payment_id>/', views.payment_detail,              name='payment_detail'),
    
    # Export functionality
    path('export/csv/',           views.export_payments_csv,         name='export_csv'),
    path('export/excel/',         views.export_payments_excel,       name='export_excel'),
    
    # Import functionality
    path('import/',               views_import.import_payments,      name='import_payments'),
    path('import/<int:import_id>/easypay/', 
                                 views_import.process_easypay_import, name='process_easypay_import'),
    path('import/<int:import_id>/linkserv/', 
                                 views_import.process_linkserv_import, name='process_linkserv_import'),
    path('import/<int:import_id>/bank-reconciliation/', 
                                 views_import.process_bank_reconciliation_import, name='process_bank_reconciliation_import'),
    path('import/<int:import_id>/', 
                                 views_import.import_detail,         name='import_detail'),
    path('import/record/<int:record_id>/process/', 
                                 views_import.process_unmatched_record, name='process_unmatched_record'),
    
    # Import logs
    path('imports/',              views_logs.import_log_list,     name='import_log_list'),
    path('imports/<int:log_id>/download-errors/', 
                                 views_logs.download_error_csv,    name='download_error_csv'),

    # Paid Policies Monthly Reconciliation (Step 1)
    path('paid-policies/', views_paid_policies.paid_policies_input, name='paid_policies_input'),
    path('paid-policies/<int:batch_id>/', views_paid_policies.paid_policies_input, name='paid_policies_batch'),
    path('paid-policies/<int:batch_id>/apply/', views_paid_policies.apply_paid_policy_batch, name='apply_paid_policy_batch'),

    # PayFast Recurring Card Subscriptions & Once-Off Payment Links
    path('payfast/itn/', views_payfast.payfast_itn, name='payfast_itn'),
    path('payfast/start/<int:policy_id>/', views_payfast.payfast_start_for_policy, name='payfast_start'),
    path('payfast/checkout/<str:signed_token>/', views_payfast.payfast_checkout, name='payfast_checkout'),
    path('payfast/return/<str:signed_token>/', views_payfast.payfast_return, name='payfast_return'),
    path('payfast/cancel/<str:signed_token>/', views_payfast.payfast_cancel, name='payfast_cancel'),
    path('payfast/once-off/create/<int:policy_id>/', views_payfast.payfast_create_onceoff_link, name='payfast_create_onceoff_link'),
    path('payfast/once-off/<str:signed_token>/', views_payfast.payfast_onceoff_checkout, name='payfast_onceoff_checkout'),
    path('payfast/once-off/return/<str:signed_token>/', views_payfast.payfast_onceoff_return, name='payfast_onceoff_return'),
    path('payfast/once-off/cancel/<str:signed_token>/', views_payfast.payfast_onceoff_cancel, name='payfast_onceoff_cancel'),
    path('payfast/policy/<int:policy_id>/<str:action>/', views_payfast.payfast_manage_subscription, name='payfast_manage_subscription'),
]
