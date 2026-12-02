from django.urls import path

from . import views

app_name = "tenants"

urlpatterns = [
    path("switch-role/", views.switch_role, name="switch_role"),
    path("no-access/", views.no_access, name="no_access"),
    path("setup/account/", views.account_settings, name="account_settings"),
    path("setup/enable-features/", views.enable_features, name="enable_features"),
    path("setup/account/single-sign-on/", views.sso_settings, name="sso_settings"),
    path("setup/account/exports/<int:pk>/", views.export_download, name="export_download"),
]
