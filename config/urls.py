from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path

from expenses.health import healthz

urlpatterns = [
    path("healthz/", healthz, name="healthz"),
    path("admin/", admin.site.urls),
    path("accounts/login/", auth_views.LoginView.as_view(), name="login"),
    path("accounts/logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("api/v1/", include("api.urls")),
    path("", include("tenants.urls")),
    path("", include("expenses.urls")),
]
# MEDIA (receipts) is deliberately NOT served as static files, not even in
# DEBUG: receipts are only downloadable through expenses:receipt_download,
# which applies the same access rules as the report itself.
