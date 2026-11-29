from django.core.management.base import BaseCommand, CommandError

from netsuite.exceptions import NetSuiteError
from netsuite.sync import pull_reference_data
from tenants.commands import add_company_argument, companies
from tenants.context import tenant_context


class Command(BaseCommand):
    help = ("Pull employees, expense categories, currencies, subsidiaries, departments, classes and locations "
            "from each company's NetSuite account.")

    def add_arguments(self, parser):
        add_company_argument(parser)

    def handle(self, *args, **options):
        failed = []
        for company in companies(options):
            self.stdout.write(f"[{company.slug}] Pulling reference data from NetSuite…")
            with tenant_context(company):
                try:
                    pull_reference_data(stdout=self.stdout)
                except NetSuiteError as exc:
                    self.stderr.write(self.style.ERROR(f"[{company.slug}] {exc}"))
                    failed.append(company.slug)
        if failed:
            raise CommandError(f"Failed for: {', '.join(failed)}")
        self.stdout.write(self.style.SUCCESS("Done."))
