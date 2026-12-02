from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularRedocView, SpectacularSwaggerSplitView
from rest_framework.routers import DefaultRouter

from . import netsuite_inbound, views

app_name = "api"

router = DefaultRouter()
router.register("reports", views.ExpenseReportViewSet, basename="report")
router.register(r"reports/(?P<report_pk>\d+)/lines", views.ExpenseLineViewSet, basename="line")
router.register("integration/sync-logs", views.SyncLogViewSet, basename="synclog")
router.register("integration/logs", views.IntegrationLogViewSet, basename="integrationlog")
router.register("delegations", views.DelegationViewSet, basename="delegation")
router.register("saved-searches", views.SavedSearchViewSet, basename="savedsearch")
router.register("card-transactions", views.CardTransactionViewSet, basename="cardtransaction")

urlpatterns = [
    path("auth/token/", views.LoginView.as_view(), name="token"),
    path("auth/token/refresh/", views.RefreshView.as_view(), name="token-refresh"),
    path("auth/logout/", views.LogoutView.as_view(), name="logout"),
    path("auth/sso/token/", views.SsoTokenView.as_view(), name="sso-token"),
    path("me/", views.MeView.as_view(), name="me"),
    path("expense-categories/", views.ExpenseCategoryList.as_view(), name="expense-categories"),
    path("currencies/", views.CurrencyList.as_view(), name="currencies"),
    path("allowance-rates/", views.AllowanceRateList.as_view(), name="allowance-rates"),
    path("custom-fields/", views.CustomFieldList.as_view(), name="custom-fields"),
    path("transaction-types/", views.TransactionTypeList.as_view(), name="transaction-types"),
    path("exchange-rates/", views.ExchangeRateView.as_view(), name="exchange-rates"),
    path("integration/refresh-reference-data/", views.RefreshReferenceDataView.as_view(), name="refresh-reference"),
    path("netsuite/expense-report-status/", netsuite_inbound.ExpenseReportStatusFromNetSuite.as_view(),
         name="netsuite-expense-report-status"),
    path("netsuite/expense-report-deleted/", netsuite_inbound.ExpenseReportDeletedInNetSuite.as_view(),
         name="netsuite-expense-report-deleted"),
    path("schema/", SpectacularAPIView.as_view(api_version="v1"), name="schema"),
    path("docs/", SpectacularSwaggerSplitView.as_view(url_name="api:schema"), name="docs"),
    path("redoc/", SpectacularRedocView.as_view(url_name="api:schema"), name="redoc"),
    path("", include(router.urls)),
]
