from django.urls import path
from . import views

app_name = "claims"

urlpatterns = [
    path('', views.claims_home, name='claims_home'),
    path('submit/', views.submit_claim, name='submit'),
    path('submit/<int:policy_id>/', views.submit_claim, name='submit_for_policy'),
    path('status/', views.claim_status, name='status'),
    path('<int:pk>/', views.claim_detail, name='detail'),
    path('<int:pk>/assess/', views.assess_claim, name='assess'),
    path('<int:pk>/documents/upload/', views.upload_claim_document, name='upload_document'),
    path('api/policy/<int:policy_id>/lives/', views.policy_insured_lives_api, name='policy_lives_api'),
]
