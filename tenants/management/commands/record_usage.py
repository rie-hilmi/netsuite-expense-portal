from datetime import date

from django.core.management.base import BaseCommand, CommandError

from tenants.models import Tenant
from tenants.usage import record, record_all


class Command(BaseCommand):
    help = "Record each account's usage for a month (default: this month). Runs daily as a schedule."

    def add_arguments(self, parser):
        parser.add_argument("--month", help="YYYY-MM (default: this month)")
        parser.add_argument("--account", help="Only this account (slug)")

    def handle(self, *args, **options):
        month = None
        if options["month"]:
            try:
                month = date.fromisoformat(options["month"] + "-01")
            except ValueError:
                raise CommandError("Use --month YYYY-MM.") from None
        if options["account"]:
            tenant = Tenant.objects.filter(slug=options["account"]).first()
            if tenant is None:
                raise CommandError(f"No account '{options['account']}'.")
            usage = record(tenant, month)
            self.stdout.write(f"{tenant.name} {usage.month:%Y-%m}: {usage.active_users} active users, "
                              f"{usage.reports_submitted} reports submitted")
        else:
            self.stdout.write(f"Usage recorded for {record_all(month)} account(s).")
