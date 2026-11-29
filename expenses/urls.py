from django.urls import path

from . import setup_views, views

app_name = "expenses"

urlpatterns = [
    path("", views.report_list, name="report_list"),
    path("subsidiary/", views.select_employee, name="select_employee"),
    path("reports/new/", views.report_edit, name="report_create"),
    path("reports/<int:pk>/", views.report_detail, name="report_detail"),
    path("reports/<int:pk>/edit/", views.report_edit, name="report_edit"),
    path("reports/<int:pk>/submit/", views.report_submit, name="report_submit"),
    path("reports/<int:pk>/create-settlement/", views.create_settlement, name="create_settlement"),
    path("reports/<int:pk>/return-proof/", views.return_proof_download, name="return_proof_download"),
    path("reports/<int:pk>/delete/", views.report_delete, name="report_delete"),
    path("reports/<int:pk>/approve/", views.report_approve, name="report_approve"),
    path("reports/<int:pk>/reject/", views.report_reject, name="report_reject"),
    path("reports/<int:pk>/sync/", views.report_sync, name="report_sync"),
    path("approvals/", views.approval_list, name="approval_list"),
    path("out-of-office/", views.delegations, name="delegations"),
    path("approval-rules/", views.approval_rules, name="approval_rules"),
    path("team/", views.team_list, name="team_list"),
    path("integration/", views.integration, name="integration"),
    path("receipts/<int:line_id>/", views.receipt_download, name="receipt_download"),
    path("exchange-rate/", views.exchange_rate, name="exchange_rate"),
    path("setup/netsuite-connection/", setup_views.netsuite_connection, name="netsuite_connection"),
    path("setup/<slug:key>/", setup_views.setup_list, name="setup_list"),
    path("setup/<slug:key>/new/", setup_views.setup_edit, name="setup_add"),
    path("setup/<slug:key>/<int:pk>/", setup_views.setup_edit, name="setup_edit"),
    path("setup/<slug:key>/<int:pk>/delete/", setup_views.setup_delete, name="setup_delete"),
]
