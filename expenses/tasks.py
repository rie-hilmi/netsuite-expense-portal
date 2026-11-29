"""
Background jobs. Enqueue with `enqueue("expenses.tasks.<name>", *args)`.

Jobs take IDs, not model instances, so they always work on fresh data and
are safe to run late or twice. A job queued during a request runs for the same
company (tenants.jobs.run_in_tenant); scheduled jobs run once per company
(@per_tenant).
"""
import logging

from django.conf import settings

from tenants.jobs import per_tenant

logger = logging.getLogger("expenses")


def enqueue(func_path: str, *args, **kwargs):
    """Queue a job for the worker (runs inline when Q_CLUSTER['sync'] is true)."""
    from django_q.tasks import async_task

    from tenants.context import get_current_tenant

    tenant = get_current_tenant()
    if tenant is None:
        return async_task(func_path, *args, **kwargs)
    return async_task("tenants.jobs.run_in_tenant", tenant.pk, func_path, *args, **kwargs)


def push_report(report_id: int):
    """Post one approved report to NetSuite. Failures are recorded and retried by the schedule."""
    from expenses.models import ExpenseReport
    from netsuite.exceptions import NetSuiteError
    from netsuite.sync import push_expense_report

    report = ExpenseReport.objects.filter(pk=report_id).first()
    if report is None or report.status != ExpenseReport.Status.APPROVED \
            or report.sync_status == ExpenseReport.SyncStatus.SENT:
        return "skipped"
    try:
        push_expense_report(report)
    except NetSuiteError as exc:
        return f"failed: {exc}"  # stored on the report + IntegrationLog; retried by retry_failed_pushes
    return "sent"


@per_tenant
def retry_failed_pushes():
    from netsuite.sync import push_pending_reports

    ok, failed = push_pending_reports(max_attempts=settings.NETSUITE.get("MAX_PUSH_ATTEMPTS", 5))
    return f"{ok} posted, {failed} failed"


@per_tenant
def refresh_reference_data():
    from netsuite.sync import pull_reference_data

    return pull_reference_data()


def purge_integration_logs():
    from datetime import timedelta

    from django.utils import timezone

    from expenses.models import IntegrationLog

    from expenses.models import IdempotencyKey

    cutoff = timezone.now() - timedelta(days=settings.INTEGRATION_LOG_RETENTION_DAYS)
    deleted = IntegrationLog.all_tenants.filter(created_at__lt=cutoff).delete()[0]   # every company
    expired = timezone.now() - timedelta(hours=settings.IDEMPOTENCY_KEY_TTL_HOURS)
    IdempotencyKey.objects.filter(created_at__lt=expired).delete()
    return deleted


@per_tenant
def send_approval_reminders():
    from expenses.services import send_approval_reminders as run

    return f"{run()} reminder(s) sent"
