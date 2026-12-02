from datetime import datetime, time, timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone
from django_q.models import Schedule

# name: (function, schedule type, minutes, daily time)
SCHEDULES = {
    "Retry failed NetSuite pushes": ("expenses.tasks.retry_failed_pushes", Schedule.MINUTES, 15, None),
    "Refresh reference data from NetSuite": ("expenses.tasks.refresh_reference_data", Schedule.DAILY, None, time(2, 0)),
    "Purge old integration logs": ("expenses.tasks.purge_integration_logs", Schedule.DAILY, None, time(3, 30)),
    "Send approval reminders": ("expenses.tasks.send_approval_reminders", Schedule.DAILY, None, time(7, 0)),
    "Send settlement reminders": ("expenses.tasks.send_settlement_reminders", Schedule.DAILY, None, time(7, 15)),
    "Create recurring reports": ("expenses.tasks.create_recurring_reports", Schedule.DAILY, None, time(5, 30)),
    "Record usage": ("expenses.tasks.record_usage", Schedule.DAILY, None, time(3, 45)),
    "Check operations (heartbeat and alerts)": ("expenses.tasks.check_operations", Schedule.MINUTES, 10, None),
    "Purge expired data exports": ("expenses.tasks.purge_exports", Schedule.DAILY, None, time(3, 55)),
    "Purge old sign-in attempts": ("expenses.tasks.purge_login_attempts", Schedule.DAILY, None, time(3, 50)),
}


def next_daily(at: time):
    now = timezone.localtime()
    run = timezone.make_aware(datetime.combine(now.date(), at))
    return run if run > now else run + timedelta(days=1)


class Command(BaseCommand):
    help = "Create or update the background job schedules (idempotent; run on every deploy)."

    def handle(self, *args, **options):
        for name, (func, kind, minutes, at) in SCHEDULES.items():
            defaults = {"func": func, "schedule_type": kind, "minutes": minutes, "repeats": -1}
            existing = Schedule.objects.filter(name=name).first()
            if existing is None or existing.schedule_type != kind or existing.func != func:
                defaults["next_run"] = next_daily(at) if at else timezone.now()
            Schedule.objects.update_or_create(name=name, defaults=defaults)
            self.stdout.write(f"  {name}: {func}")
        stale = Schedule.objects.filter(func__startswith="expenses.tasks.").exclude(name__in=SCHEDULES)
        if stale.exists():
            self.stdout.write(f"  removing {stale.count()} old schedule(s)")
            stale.delete()
        self.stdout.write(self.style.SUCCESS("Schedules are up to date."))
