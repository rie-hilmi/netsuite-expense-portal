from django.contrib import admin
from django.contrib.auth import views as auth_views

from tenants import auth_views as security_views
from tenants import sso
from tenants.i18n import set_language
from django.urls import include, path

from config.csp import csp_report
from tenants.mail import webhook as mail_webhook
from tenants.monitoring import deep_health
from expenses.health import healthz

urlpatterns = [
    path("healthz/", healthz, name="healthz"),
    path("healthz/deep/", deep_health, name="deep_health"),
    path("csp-report/", csp_report, name="csp_report"),
    path("webhooks/email/<slug:provider>/<str:token>/", mail_webhook, name="email_webhook"),
    path("admin/", admin.site.urls),
    path("accounts/login/", security_views.LoginView.as_view(), name="login"),
    path("accounts/login/code/", security_views.login_code, name="login_code"),
    path("accounts/security/", security_views.security_page, name="security"),
    path("accounts/password/<str:uidb64>/<str:token>/", security_views.set_password, name="set_password"),
    path("accounts/password/forgot/", security_views.forgot_password, name="forgot_password"),
    path("accounts/language/", set_language, name="set_language"),
    path("accounts/sso/", sso.start, name="sso_start"),
    path("accounts/sso/callback/", sso.callback, name="sso_callback"),
    path("accounts/logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("api/v1/", include("api.urls")),
    path("", include("tenants.urls")),
    path("", include("expenses.urls")),
]
# MEDIA (receipts) is deliberately NOT served as static files, not even in
# DEBUG: receipts are only downloadable through expenses:receipt_download,
# which applies the same access rules as the report itself.
