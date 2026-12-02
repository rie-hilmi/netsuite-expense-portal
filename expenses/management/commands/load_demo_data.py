from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management.base import BaseCommand

from netsuite.client import MockNetSuiteClient
from netsuite.sync import pull_reference_data
from tenants.context import tenant_context
from tenants.models import Tenant, TenantRole

PASSWORD = "demo1234"

FINANCE_MODELS = ["approvalrule", "approvalrulestep", "approvalgroup", "categorylimit", "savedsearch"]


class Command(BaseCommand):
    help = ("Create two demo accounts (simulated NetSuite) with users, roles, approval rules and limits. "
            "For local development only. Password for every demo login: demo1234.")

    def add_arguments(self, parser):
        parser.add_argument("--samples", type=int, default=None, metavar="N",
                            help="Sample transactions for the first N employee records only (0: none). "
                                 "Default: every employee.")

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
            _demo_custom_fields()
            from expenses import demo_samples
            demo_samples.ensure_employees()          # 24 people in a hierarchy across both subsidiaries
            if options["samples"] != 0:
                demo_samples.generate(stdout=self.stdout, limit=options["samples"])
            demo.load_extras(stdout=self.stdout)
            # Expense delegate: Fiona (Finance) can enter expense reports for Alex Manager
            from expenses.models import Employee
            for emp in Employee.objects.filter(email__iexact="manager@example.com"):
                emp.expense_delegates.add(*get_user_model().objects.filter(email="finance@example.com"))

        # --- Account 2: a second client, to show separation and switching ---------------
        second, _ = Tenant.objects.get_or_create(slug="second", defaults={"name": "Second Company"})
        with tenant_context(second):
            finance_role(second)
            demo.demo_login("admin@second.example.com", "Sid", "Second", is_admin=True)
            demo.demo_login("admin@example.com", is_admin=True)            # one login, two accounts
            demo.demo_login("manager@example.com", roles=["Finance"])      # a different role here
            demo.demo_login("employee@example.com")
            pull_reference_data(client=MockNetSuiteClient(), stdout=self.stdout)

        # Plans (system owner) and this month's usage
        from datetime import timedelta
        from decimal import Decimal

        from django.utils import timezone

        from tenants.models import Plan
        from tenants.usage import record_all

        plans = {}
        for name, price, included, extra, limit in (("Starter", "49", 10, "5", 25), ("Business", "199", 50, "4", None),
                                                    ("Enterprise", "990", 300, "3", None)):
            plans[name], _ = Plan.objects.get_or_create(name=name, defaults={
                "monthly_price": Decimal(price), "included_users": included, "price_per_extra_user": Decimal(extra),
                "max_users": limit})
        Tenant.objects.filter(pk=first.pk, plan=None).update(plan=plans["Business"])
        Tenant.objects.filter(pk=second.pk, plan=None).update(
            plan=plans["Starter"], trial_ends_on=timezone.localdate() + timedelta(days=14))
        Tenant.objects.filter(pk=second.pk).update(language="id")      # shows the account default language
        record_all()

        self.stdout.write(self.style.SUCCESS(
            "Demo accounts: 'Demo Company' and 'Second Company'. Log in by e-mail, password demo1234:\n"
            "  admin@example.com      administrator of both accounts (switch with 'Change role')\n"
            "  manager@example.com    employee in Demo Company, Finance role in Second Company\n"
            "  finance@example.com    expense delegate of Alex Manager: can enter reports for him\n"
            "  staff@ / employee@ / finance@example.com, approvers cfo@, sales.director@, eng.lead@, "
            "treasury@, country.manager@, engineer@example.com\n"
            "  admin@second.example.com   administrator of Second Company only (pages in Indonesian)\n"
            "  platform@example.com   system owner: Django admin at /admin/ (accounts)"))


def finance_role(tenant):
    role, _ = TenantRole.objects.get_or_create(
        name="Finance", defaults={"description": "Sees every report, re-sends to NetSuite, manages routing and limits."})
    role.restriction = "none"          # Restrictions tab: every report in the account
    role.save(update_fields=["restriction"])
    role.permissions.add(
        *Permission.objects.filter(codename__in=["sync_expensereport",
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


DEMO_FIELDS = [
    # scope, key, label, type, NetSuite field, NetSuite list, required, only for types (kinds), help
    ("header", "cost_center", "Cost center", "ns_list", "custbody_cost_center", "customlist_cost_center", True, [],
     "From the NetSuite list 'Cost Center'."),
    ("header", "project_code", "Project code", "text", "custbody_project_code", "", False, [],
     "e.g. PRJ-104, when the trip is for a customer project."),
    ("line", "attendees", "Attendees", "number", "custcol_attendees", "", False, ["reimbursement"],
     "Meals and entertainment: number of people."),
    ("line", "customer_ref", "Customer ref.", "text", "custcol_customer_ref", "", False, [], ""),
]


def _demo_custom_fields():
    from expenses.custom_fields import refresh_options
    from expenses.models import CustomField, ExpenseTransactionType

    for order, (scope, key, label, kind, ns_field, ns_list, required, kinds, help_text) in enumerate(DEMO_FIELDS):
        field, _ = CustomField.objects.update_or_create(scope=scope, key=key, defaults={
            "label": label, "field_type": kind, "ns_field": ns_field, "ns_list": ns_list, "required": required,
            "help_text": help_text, "order": (order + 1) * 10})
        field.transaction_types.set(ExpenseTransactionType.objects.filter(kind__in=kinds))
        refresh_options(field)
