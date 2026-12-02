"""
Operations monitoring: is ClaimBucket healthy, and tell the owner when it is not.

* `/healthz/` – liveness for the hosting platform (the app answers, the database answers).
* `/healthz/deep/` – everything below, for an external uptime monitor (UptimeRobot, Better Stack, Pingdom…):
  200 when healthy, 503 with the failing checks otherwise. Protected by HEALTHZ_TOKEN when set
  (`?token=` or the `X-Health-Token` header).
* `check_operations` (scheduled every 10 minutes on the worker) e-mails OPS_ALERT_EMAILS (default: the system
  owners' addresses) when a check fails or background jobs failed, at most once an hour per problem, and once
  more when it is resolved. A dead worker cannot send e-mail: that is what the external monitor is for.

Checks: database, worker heartbeat, job queue backlog, failed jobs (last hour), reports that failed to post
to NetSuite.
"""
import logging
import secrets
from dataclasses import asdict, dataclass
from datetime import timedelta

from django.conf import settings
from django.core.mail import send_mail
from django.db import connection
from django.http import JsonResponse
from django.utils import timezone

logger = logging.getLogger("tenants.monitoring")


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


def beat(name="worker", detail=""):
    from .models import Heartbeat

    Heartbeat.objects.update_or_create(name=name, defaults={"at": timezone.now(), "detail": detail})


def _database():
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        return Check("database", True, "answers")
    except Exception as exc:  # noqa: BLE001
        return Check("database", False, f"unreachable: {type(exc).__name__}")


def _worker():
    from .models import Heartbeat

    if settings.Q_CLUSTER.get("sync"):
        return Check("worker", True, "jobs run inside the web process (TASKS_SYNC)")
    last = Heartbeat.objects.filter(name="worker").values_list("at", flat=True).first()
    if last is None:
        return Check("worker", False, "no heartbeat yet: is the worker running and `setup_schedules` done?")
    minutes = int((timezone.now() - last).total_seconds() // 60)
    ok = minutes < settings.MONITOR_WORKER_STALE_MINUTES
    return Check("worker", ok, f"last heartbeat {minutes} min ago")


def _queue():
    from django_q.models import OrmQ

    waiting = OrmQ.objects.count()
    return Check("queue", waiting <= settings.MONITOR_QUEUE_MAX, f"{waiting} job(s) waiting")


def _failed_jobs():
    from django_q.models import Failure

    since = timezone.now() - timedelta(hours=1)
    failed = list(Failure.objects.filter(stopped__gte=since).values_list("func", flat=True))
    ok = len(failed) <= settings.MONITOR_FAILED_JOBS_MAX
    names = ", ".join(sorted(set(failed)))[:300]
    return Check("failed_jobs", ok, f"{len(failed)} failed in the last hour" + (f": {names}" if names else ""))


def _netsuite():
    from expenses.models import ExpenseReport

    failed = ExpenseReport.all_tenants.filter(sync_status=ExpenseReport.SyncStatus.FAILED).count()
    return Check("netsuite_posting", failed <= settings.MONITOR_SYNC_FAILED_MAX,
                 f"{failed} report(s) failed to post to NetSuite")


def run_checks() -> list[Check]:
    results = [_database()]
    if not results[0].ok:
        return results
    for check in (_worker, _queue, _failed_jobs, _netsuite):
        try:
            results.append(check())
        except Exception as exc:  # noqa: BLE001 - a broken check is itself a problem
            results.append(Check(check.__name__.strip("_"), False, f"check failed: {type(exc).__name__}"))
    return results


def deep_health(request):
    token = settings.HEALTHZ_TOKEN
    given = request.GET.get("token") or request.headers.get("X-Health-Token", "")
    if token and not secrets.compare_digest(given, token):
        return JsonResponse({"status": "forbidden"}, status=403)
    results = run_checks()
    healthy = all(c.ok for c in results)
    return JsonResponse({"status": "ok" if healthy else "error", "checks": [asdict(c) for c in results]},
                        status=200 if healthy else 503)


def alert_recipients():
    if settings.OPS_ALERT_EMAILS:
        return settings.OPS_ALERT_EMAILS
    from django.contrib.auth import get_user_model

    return list(get_user_model().objects.filter(is_superuser=True, is_active=True).exclude(email="")
                .values_list("email", flat=True))


def check_operations():
    """Scheduled: e-mail the owner about new problems (hourly while they last) and when they are resolved."""
    from .models import Heartbeat

    beat()
    now = timezone.now()
    results = run_checks()
    problems = {c.name: c for c in results if not c.ok}
    open_alerts = {h.name.removeprefix("alert:"): h for h in Heartbeat.objects.filter(name__startswith="alert:")}
    due = [c for name, c in problems.items()
           if name not in open_alerts or now - open_alerts[name].at >= timedelta(minutes=settings.MONITOR_REALERT_MINUTES)]
    resolved = [name for name in open_alerts if name not in problems]
    recipients = alert_recipients()
    if due and recipients:
        lines = [f"- {c.name}: {c.detail}" for c in problems.values()]
        send_mail(f"[ClaimBucket] {len(problems)} problem(s): {', '.join(problems)}",
                  "Monitoring found problems:\n\n" + "\n".join(lines)
                  + f"\n\nDetails: {settings.PORTAL_BASE_URL}/admin/tenants/heartbeat/\n",
                  settings.DEFAULT_FROM_EMAIL, recipients)
    for c in due:
        Heartbeat.objects.update_or_create(name=f"alert:{c.name}", defaults={"at": now, "detail": c.detail})
    if resolved:
        if recipients:
            send_mail(f"[ClaimBucket] Resolved: {', '.join(resolved)}",
                      "These problems are no longer found:\n\n" + "\n".join(f"- {n}" for n in resolved),
                      settings.DEFAULT_FROM_EMAIL, recipients)
        Heartbeat.objects.filter(name__in=[f"alert:{n}" for n in resolved]).delete()
    if problems:
        logger.warning("Operations problems: %s", "; ".join(f"{c.name}: {c.detail}" for c in problems.values()))
    return f"{len(problems)} problem(s), {len(due)} alerted, {len(resolved)} resolved"
