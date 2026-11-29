from django.core.management.base import BaseCommand

from netsuite.sync import push_pending_reports
from tenants.commands import add_company_argument, companies
from tenants.context import tenant_context


class Command(BaseCommand):
    help = "Push approved (and previously failed) expense reports to NetSuite, per company. Schedule this with cron."

    def add_arguments(self, parser):
        parser.add_argument("--max-attempts", type=int, default=5, help="Skip reports that already failed this often.")
        add_company_argument(parser)

    def handle(self, *args, **options):
        for company in companies(options):
            with tenant_context(company):
                ok, failed = push_pending_reports(max_attempts=options["max_attempts"])
            style = self.style.SUCCESS if not failed else self.style.WARNING
            self.stdout.write(style(f"[{company.slug}] {ok} report(s) posted, {failed} failed."))
