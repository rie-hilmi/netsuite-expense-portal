from django.core.management.base import BaseCommand, CommandError

from netsuite.exceptions import NetSuiteError
from netsuite.sync import pull_reference_data


class Command(BaseCommand):
    help = "Pull employees, expense categories, currencies, subsidiaries, departments, classes and locations from NetSuite."

    def handle(self, *args, **options):
        self.stdout.write("Pulling reference data from NetSuite…")
        try:
            pull_reference_data(stdout=self.stdout)
        except NetSuiteError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS("Done."))
