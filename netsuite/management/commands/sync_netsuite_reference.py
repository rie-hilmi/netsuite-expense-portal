from django.core.management.base import BaseCommand, CommandError

from netsuite.exceptions import NetSuiteError
from netsuite.sync import pull_reference_data
from tenants.commands import add_account_argument, accounts
from tenants.context import tenant_context


class Command(BaseCommand):
    help = ("Pull employees, expense categories, currencies, subsidiaries, departments, classes and locations "
            "from NetSuite, for each account.")

    def add_arguments(self, parser):
        add_account_argument(parser)

    def handle(self, *args, **options):
        failed = []
        for account in accounts(options):
            self.stdout.write(f"[{account.slug}] Pulling reference data from NetSuite…")
            with tenant_context(account):
                try:
                    pull_reference_data(stdout=self.stdout)
                except NetSuiteError as exc:
                    self.stderr.write(self.style.ERROR(f"[{account.slug}] {exc}"))
                    failed.append(account.slug)
        if failed:
            raise CommandError(f"Failed for: {', '.join(failed)}")
        self.stdout.write(self.style.SUCCESS("Done."))
