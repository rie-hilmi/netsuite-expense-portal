"""
Background jobs. Enqueue with `enqueue("expenses.tasks.<name>", *args)`.

Jobs take IDs, not model instances, so they always work on fresh data and
are safe to run late or twice. A job queued during a request runs for the same
account (tenants.jobs.run_in_tenant); scheduled jobs run once per account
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
    except Exception as exc:     # never let posting break the approval that triggered it
        logger.exception("Unexpected error posting expense report %s to NetSuite", report_id)
        ExpenseReport.objects.filter(pk=report_id, ns_internal_id="").update(
            sync_status=ExpenseReport.SyncStatus.FAILED,
            last_sync_error=f"Unexpected error while posting to NetSuite: {exc}"[:2000])
        return f"failed: {exc}"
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
    deleted = IntegrationLog.all_tenants.filter(created_at__lt=cutoff).delete()[0]   # every account
    expired = timezone.now() - timedelta(hours=settings.IDEMPOTENCY_KEY_TTL_HOURS)
    IdempotencyKey.objects.filter(created_at__lt=expired).delete()
    return deleted


@per_tenant
def send_approval_reminders():
    from tenants.features import enabled

    if not enabled("approvals"):
        return "approval routing is turned off"
    from expenses.services import send_approval_reminders as run

    return f"{run()} reminder(s) sent"


@per_tenant
def send_settlement_reminders():
    from tenants.features import enabled

    if not enabled("cash_advance"):
        return "cash advances are turned off"
    from expenses.advances import send_settlement_reminders as run

    return f"{run()} settlement reminder(s) sent"


def record_usage():
    """Every account's usage this month (and last month on the 1st, to close it); see tenants/usage.py."""
    from datetime import timedelta

    from django.utils import timezone

    from tenants.usage import record_all

    today = timezone.localdate()
    if today.day == 1:
        record_all(today - timedelta(days=1))
    return f"usage recorded for {record_all(today)} account(s)"


def purge_login_attempts():
    """Sign-in attempts older than LOGIN_ATTEMPT_RETENTION_DAYS (tenants/lockout.py)."""
    from tenants.lockout import purge

    return f"{purge()} old sign-in attempt(s) deleted"


def check_operations():
    """Monitoring: worker heartbeat and owner alerts (tenants/monitoring.py)."""
    from tenants.monitoring import check_operations as run

    return run()


def purge_exports():
    """Account data exports past their download period (tenants/lifecycle.py)."""
    from tenants.lifecycle import purge_exports as run

    return f"{run()} expired export(s) deleted"


@per_tenant
def create_recurring_reports():
    """Drafts of recurring reports that are due (expenses/recurring.py)."""
    from tenants.features import enabled

    if not enabled("recurring_reports"):
        return "recurring reports are turned off"
    from expenses.recurring import run_due

    return f"{run_due()} draft(s) created"
