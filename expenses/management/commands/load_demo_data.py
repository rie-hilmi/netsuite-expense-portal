from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management.base import BaseCommand

from netsuite.client import MockNetSuiteClient
from netsuite.sync import pull_reference_data
from tenants.context import tenant_context
from tenants.models import Tenant, TenantRole

PASSWORD = "demo1234"

FINANCE_MODELS = ["approvalrule", "approvalrulestep", "approvalgroup", "categorylimit"]


class Command(BaseCommand):
    help = ("Create two demo accounts (simulated NetSuite) with users, roles, approval rules and limits. "
            "For local development only. Password for every demo login: demo1234.")

    def handle(self, *args, **options):
        from expenses import demo

        User = get_user_model()
        platform, created = User.objects.get_or_create(email="platform@example.com", defaults={
            "username": "platform@example.com", "first_name": "Pat", "last_name": "Platform",
            "is_staff": True, "is_superuser": True})
        if created:
            platform.set_password(PASSWORD)
            platform.save()

        # --- Account 1: the full demo (hierarchy, approval rules, limits) -----------------
        first, _ = Tenant.objects.get_or_create(slug="demo", defaults={"name": "Demo Company", "time_zone": "Asia/Jakarta"})
        if not first.logo:
            from tenants.logo import demo_logo
            first.logo = demo_logo()
            first.save(update_fields=["logo"])
        with tenant_context(first):
            finance_role(first)
            demo.demo_login("admin@example.com", "Ada", "Admin", is_admin=True)
            for email in ("staff@example.com", "employee@example.com", "manager@example.com"):
                demo.demo_login(email)
            demo.demo_login("finance@example.com", "Fiona", "Finance", roles=["Finance"])
            pull_reference_data(client=MockNetSuiteClient(), stdout=self.stdout)
            demo.load(stdout=self.stdout)
            _demo_limits()

        # --- Account 2: a second client, to show separation and switching ---------------
        second, _ = Tenant.objects.get_or_create(slug="second", defaults={"name": "Second Company"})
        with tenant_context(second):
            finance_role(second)
            demo.demo_login("admin@second.example.com", "Sid", "Second", is_admin=True)
            demo.demo_login("admin@example.com", is_admin=True)            # one login, two accounts
            demo.demo_login("manager@example.com", roles=["Finance"])      # a different role here
            demo.demo_login("employee@example.com")
            pull_reference_data(client=MockNetSuiteClient(), stdout=self.stdout)

        self.stdout.write(self.style.SUCCESS(
            "Demo accounts: 'Demo Company' and 'Second Company'. Log in by e-mail, password demo1234:\n"
            "  admin@example.com      administrator of both accounts (switch with 'Change role')\n"
            "  manager@example.com    employee in Demo Company, Finance role in Second Company\n"
            "  staff@ / employee@ / finance@example.com, approvers cfo@, sales.director@, eng.lead@, "
            "treasury@, country.manager@, engineer@example.com\n"
            "  admin@second.example.com   administrator of Second Company only\n"
            "  platform@example.com   platform operator (Platform → Accounts)"))


def finance_role(tenant):
    role, _ = TenantRole.objects.get_or_create(
        name="Finance", defaults={"description": "Sees every report, re-sends to NetSuite, manages routing and limits."})
    role.permissions.add(
        *Permission.objects.filter(codename__in=["view_all_expensereport", "sync_expensereport",
                                                 "view_expensecategory"]),
        *Permission.objects.filter(content_type__app_label="expenses", content_type__model__in=FINANCE_MODELS),
    )
    return role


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
