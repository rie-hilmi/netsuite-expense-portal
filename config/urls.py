from django.contrib import admin
from django.contrib.auth import views as auth_views

from tenants import auth_views as security_views
from django.urls import include, path

from expenses.health import healthz

urlpatterns = [
    path("healthz/", healthz, name="healthz"),
    path("admin/", admin.site.urls),
    path("accounts/login/", security_views.LoginView.as_view(), name="login"),
    path("accounts/login/code/", security_views.login_code, name="login_code"),
    path("accounts/security/", security_views.security_page, name="security"),
    path("accounts/password/<str:uidb64>/<str:token>/", security_views.set_password, name="set_password"),
    path("accounts/password/forgot/", security_views.forgot_password, name="forgot_password"),
    path("accounts/logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("api/v1/", include("api.urls")),
    path("", include("tenants.urls")),
    path("", include("expenses.urls")),
]
# MEDIA (receipts) is deliberately NOT served as static files, not even in
# DEBUG: receipts are only downloadable through expenses:receipt_download,
# which applies the same access rules as the report itself.
