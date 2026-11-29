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
                "approvalrule", "approvalrulestep", "approvalgroup", "categorylimit"]),
            # ...and the expense policy limits (categories themselves come from NetSuite: view only)
            *Permission.objects.filter(codename="view_expensecategory"),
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
        # Administrator: does everything in the portal (Setup menu); the Django admin stays as a fallback.
        admin, created = User.objects.get_or_create(username="admin", defaults={
            "email": "admin@example.com", "first_name": "Ada", "last_name": "Admin",
            "is_staff": True, "is_superuser": True})
        if created:
            admin.set_password("demo1234")
            admin.save()
        pull_reference_data(client=MockNetSuiteClient(), stdout=self.stdout)
        from expenses import demo
        demo.load(stdout=self.stdout)
        _demo_limits()
        self.stdout.write(self.style.SUCCESS(
            "Demo users (password demo1234): admin (administrator); staff -> employee -> manager hierarchy, "
            "finance, engineer; "
            "approvers cfo, sales_director, eng_lead, treasury, country_manager"
        ))


DEMO_LIMITS = [
    # category, currency, max, blocking, departments, locations
    ("Meals", "USD", 100, False, [], []),
    ("Meals", "IDR", 1_500_000, False, [], []),
    ("Meals", "USD", 150, False, ["Sales"], []),            # Sales entertains customers
    ("Meals", "IDR", 2_500_000, False, ["Sales"], []),
    ("Lodging", "USD", 400, True, [], []),                  # hard cap per night
    ("Lodging", "IDR", 3_000_000, True, [], []),
    ("Lodging", "IDR", 1_500_000, True, [], ["Jakarta Office"]),  # staying in your own city
]


def _demo_limits():
    from expenses.models import CategoryLimit, Currency, Department, ExpenseCategory, Location

    for category, symbol, amount, blocking, deps, locs in DEMO_LIMITS:
        limit, _ = CategoryLimit.objects.get_or_create(
            category=ExpenseCategory.objects.get(name=category), currency=Currency.objects.get(symbol=symbol),
            max_amount=amount, defaults={"blocking": blocking})
        limit.departments.set(Department.objects.filter(name__in=deps))
        limit.locations.set(Location.objects.filter(name__in=locs))
