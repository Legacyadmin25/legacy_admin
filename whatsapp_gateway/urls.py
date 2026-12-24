from django.urls import path

from . import views

app_name = 'whatsapp_gateway'

urlpatterns = [
    path('', views.whatsapp_webhook, name='webhook'),
]
