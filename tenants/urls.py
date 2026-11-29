from django.urls import path

from . import views

app_name = "tenants"

urlpatterns = [
    path("switch-role/", views.switch_role, name="switch_role"),
    path("no-access/", views.no_access, name="no_access"),
    path("setup/account/", views.account_settings, name="account_settings"),
]
