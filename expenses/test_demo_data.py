from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from netsuite import client as ns_client

from . import routing
from .admin import shadowed_by
from tenants.context import _current
from tenants.models import Tenant

from .models import ApprovalRule, Department, Employee, ExpenseTransactionType, Subsidiary


class DemoApprovalRulesTests(TestCase):
    """load_demo_data builds two accounts; these tests look at the main one ('demo')."""

    def setUp(self):
        ns_client.reset_clients()
        call_command("load_demo_data", samples=0, stdout=StringIO())
        token = _current.set(Tenant.objects.get(slug="demo"))
        self.addCleanup(_current.reset, token)

    def test_two_separate_accounts(self):
        from django.contrib.auth import get_user_model

        from tenants import roles
        from tenants.context import tenant_context
        second = Tenant.objects.get(slug="second")
        with tenant_context(second):
            self.assertFalse(ApprovalRule.objects.exists())           # rules belong to the demo account
            self.assertEqual(Employee.objects.count(), 4)               # its own copy of the NetSuite data
        admin = get_user_model().objects.get(email="admin@example.com")
        self.assertEqual({(c.tenant.slug, c.role_name) for c in roles.choices_for(admin)},
                         {("demo", "Administrator"), ("second", "Administrator")})
        manager = get_user_model().objects.get(email="manager@example.com")
        self.assertEqual({(c.tenant.slug, c.role_name) for c in roles.choices_for(manager)},
                         {("demo", "Employee"), ("second", "Finance")})

    def test_rules_cover_every_type_department_and_subsidiary(self):
        rules = ApprovalRule.objects.filter(is_active=True)
        self.assertGreaterEqual(rules.count(), 15)
        self.assertEqual({r.transaction_type.kind for r in rules if r.transaction_type},
                         {"reimbursement", "petty_cash", "cash_advance"})
        self.assertTrue(rules.filter(settlement="only").exists())
        self.assertEqual({r.department.name for r in rules if r.department}, set(   # top-level departments
            Department.objects.filter(parent__isnull=True).values_list("name", flat=True)))
        self.assertEqual({r.subsidiary.name for r in rules if r.subsidiary} | {"Parent Company"},
                         set(Subsidiary.objects.values_list("name", flat=True)))
        self.assertTrue(ApprovalRule.objects.filter(is_active=False).exists())
        self.assertEqual([r.name for r in rules if shadowed_by(r)], [])
        kinds = {s.approver_type for r in rules for s in r.steps.all()}
        self.assertEqual(kinds, {"person", "supervisor", "group", "finance"})
        self.assertTrue(any(s.min_amount for r in rules for s in r.steps.all()))

    def test_every_active_rule_is_reachable(self):
        used = set()
        employees = Employee.objects.exclude(user=None)
        for employee in employees:
            big = Decimal("40000000") if employee.subsidiary.currency.symbol == "IDR" else Decimal("3000")
            for kind in ("reimbursement", "petty_cash", "cash_advance"):
                for settlement in ((False, True) if kind == "cash_advance" else (False,)):
                    for amount in (Decimal("80"), Decimal("300"), big):
                        rule, rows = routing.preview(employee, ExpenseTransactionType.objects.get(kind=kind),
                                                     settlement, amount)
                        self.assertTrue(rows)
                        used.add(rule.name if rule else "Default")
        active = set(ApprovalRule.objects.filter(is_active=True).values_list("name", flat=True))
        self.assertEqual(active - used, set())

    def test_reloading_is_idempotent(self):
        before = list(ApprovalRule.objects.values_list("name", "priority").order_by("priority"))
        steps = sum(r.steps.count() for r in ApprovalRule.objects.all())
        call_command("load_demo_data", samples=0, stdout=StringIO())
        self.assertEqual(list(ApprovalRule.objects.values_list("name", "priority").order_by("priority")), before)
        self.assertEqual(sum(r.steps.count() for r in ApprovalRule.objects.all()), steps)


class DemoSampleTransactionsTests(TestCase):
    """The sample transactions (a few employees here; the demo itself uses every employee)."""

    def test_samples_cover_every_scenario(self):
        from expenses import demo_samples
        from expenses.models import ExpenseReport
        from expenses.policy import check_many

        ns_client.reset_clients()
        call_command("load_demo_data", samples=0, stdout=StringIO())
        token = _current.set(Tenant.objects.get(slug="demo"))
        self.addCleanup(_current.reset, token)
        self.assertGreaterEqual(Employee.objects.exclude(user=None).count(), 20)
        counts = demo_samples.generate(limit=4)
        scenarios = set(counts)
        for kind in ("reimbursement", "petty_cash"):
            for s in ("draft", "returned", "pending", "approved_sent", "approved_failed", "paid"):
                self.assertIn(f"{kind}:{s}", scenarios)
            for problem in demo_samples.PROBLEMS:
                self.assertIn(f"{kind}:draft_problem:{problem}", scenarios)
            for event in demo_samples.EVENTS:
                self.assertIn(f"{kind}:netsuite_event:{event}", scenarios)
        advance = {s for s in scenarios if s.startswith("cash_advance:")}
        for s in ("draft", "returned", "pending", "approved_unpaid", "settlement_draft",
                  "settlement_pending (money to return)", "settled: money returned",
                  "settled: extra money due (paid)", "settled: nothing spent (nothing posted)"):
            self.assertIn(f"cash_advance:{s}", advance)
        self.assertTrue(any(s.startswith("cash_advance:open") for s in advance))
        reports = ExpenseReport.objects.filter(is_settlement=False)
        per = reports.values_list("employee", "transaction_type__kind").distinct()
        for employee, kind in per:
            self.assertGreaterEqual(reports.filter(employee=employee, transaction_type__kind=kind).count(), 10)
        pending = list(ExpenseReport.objects.filter(status="pending_approval").for_lists())
        results = check_many(pending)                                                         # once, not per report
        self.assertFalse([r.reference for r in pending if results[r.pk].errors])               # all submittable
        self.assertIsNone(demo_samples.generate(limit=4))                                     # only once
