from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.management.base import BaseCommand

from netsuite.client import MockNetSuiteClient
from netsuite.sync import pull_reference_data


class Command(BaseCommand):
    help = "Create demo users and load mock NetSuite reference data (for local development only)."

    def handle(self, *args, **options):
        User = get_user_model()
        finance, _ = Group.objects.get_or_create(name="Finance")
        finance.permissions.add(
            *Permission.objects.filter(codename__in=["approve_any_expensereport", "sync_expensereport"]),
            # Finance manages approval routing in the portal admin
            *Permission.objects.filter(content_type__app_label="expenses", content_type__model__in=[
                "approvalrule", "approvalrulestep", "approvalgroup"]),
        )
        demo = [
            ("staff", "staff@example.com", False, []),
            ("employee", "employee@example.com", False, []),
            ("manager", "manager@example.com", False, []),
            ("finance", "finance@example.com", True, [finance]),
        ]
        for username, email, staff, groups in demo:
            user, created = User.objects.get_or_create(username=username, defaults={"email": email, "is_staff": staff})
            if created:
                user.set_password("demo1234")
                user.save()
            user.groups.add(*groups)
        pull_reference_data(client=MockNetSuiteClient(), stdout=self.stdout)
        from expenses import demo
        demo.load(stdout=self.stdout)
        from expenses.models import CategoryLimit, Currency, ExpenseCategory
        meals = ExpenseCategory.objects.get(name="Meals")
        for symbol, amount in (("USD", 100), ("IDR", 1_500_000)):
            CategoryLimit.objects.get_or_create(category=meals, currency=Currency.objects.get(symbol=symbol),
                                                defaults={"max_amount": amount})
        self.stdout.write(self.style.SUCCESS(
            "Demo users (password demo1234): staff -> employee -> manager hierarchy, finance, engineer; "
            "approvers cfo, sales_director, eng_lead, treasury, country_manager"
        ))
