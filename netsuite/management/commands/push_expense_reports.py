from django.core.management.base import BaseCommand

from netsuite.sync import push_pending_reports
from tenants.commands import add_account_argument, accounts
from tenants.context import tenant_context


class Command(BaseCommand):
    help = "Push approved (and previously failed) expense reports to NetSuite, per account. Schedule this with cron."

    def add_arguments(self, parser):
        parser.add_argument("--max-attempts", type=int, default=5, help="Skip reports that already failed this often.")
        add_account_argument(parser)

    def handle(self, *args, **options):
        for account in accounts(options):
            with tenant_context(account):
                ok, failed = push_pending_reports(max_attempts=options["max_attempts"])
            style = self.style.SUCCESS if not failed else self.style.WARNING
            self.stdout.write(style(f"[{account.slug}] {ok} report(s) posted, {failed} failed."))
