from django.urls import path

from tenants.features import require_feature

from . import approval_views, card_views, dashboard_views, deleted_views, recurring_views, search_views, setup_views, views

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
    path("reports/<int:pk>/comments/", views.report_comment, name="report_comment"),
    path("reports/<int:pk>/comments/people/", require_feature("comments")(views.comment_people), name="comment_people"),
    path("reports/<int:pk>/sync/", views.report_sync, name="report_sync"),
    path("approvals/", views.approval_list, name="approval_list"),
    path("approvals/bulk/", approval_views.approve_many, name="approve_many"),
    path("email/<slug:action>/<str:token>/", approval_views.email_action, name="email_action"),
    path("out-of-office/", require_feature("approvals")(views.delegations), name="delegations"),
    path("approval-rules/", require_feature("approvals")(views.approval_rules), name="approval_rules"),
    path("team/", views.team_list, name="team_list"),
    path("integration/", views.integration, name="integration"),
    path("receipts/<int:line_id>/", views.receipt_download, name="receipt_download"),
    path("exchange-rate/", views.exchange_rate, name="exchange_rate"),
    path("cards/", require_feature("corporate_cards")(card_views.my_card_transactions), name="card_transactions"),
    path("setup/card-transactions/import/", require_feature("corporate_cards")(card_views.card_import), name="card_import"),
    path("dashboard/", dashboard_views.dashboard, name="dashboard"),
    path("recurring/", require_feature("recurring_reports")(recurring_views.recurring_list), name="recurring_list"),
    path("recurring/<int:pk>/", require_feature("recurring_reports")(recurring_views.recurring_edit), name="recurring_edit"),
    path("reports/<int:pk>/repeat/", require_feature("recurring_reports")(recurring_views.make_recurring), name="make_recurring"),
    path("setup/deleted-records/", deleted_views.deleted_list, name="deleted_records"),
    path("setup/deleted-records/<slug:key>/<int:history_id>/", deleted_views.deleted_detail, name="deleted_record"),
    path("searches/", require_feature("saved_searches")(search_views.search_list), name="search_list"),
    path("searches/new/", require_feature("saved_searches")(search_views.search_edit), name="search_add"),
    path("searches/<int:pk>/", require_feature("saved_searches")(search_views.search_run), name="search_run"),
    path("searches/<int:pk>/edit/", require_feature("saved_searches")(search_views.search_edit), name="search_edit"),
    path("searches/<int:pk>/delete/", require_feature("saved_searches")(search_views.search_delete), name="search_delete"),
    path("searches/<int:pk>/csv/", require_feature("saved_searches")(search_views.search_csv), name="search_csv"),
    path("setup/", views.setup_manager, name="setup_manager"),
    path("setup/getting-started/", views.getting_started, name="getting_started"),
    path("setup/netsuite-connection/", setup_views.netsuite_connection, name="netsuite_connection"),
    path("setup/<slug:key>/", setup_views.setup_list, name="setup_list"),
    path("setup/<slug:key>/new/", setup_views.setup_edit, name="setup_add"),
    path("setup/<slug:key>/<int:pk>/", setup_views.setup_edit, name="setup_edit"),
    path("setup/<slug:key>/<int:pk>/delete/", setup_views.setup_delete, name="setup_delete"),
]
