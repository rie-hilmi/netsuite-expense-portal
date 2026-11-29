from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from netsuite import client as ns_client

from . import routing
from .admin import shadowed_by
from .models import ApprovalRule, Department, Employee, ExpenseTransactionType, Subsidiary


class DemoApprovalRulesTests(TestCase):
    def setUp(self):
        ns_client._mock_singleton = None
        call_command("load_demo_data", stdout=StringIO())

    def test_rules_cover_every_type_department_and_subsidiary(self):
        rules = ApprovalRule.objects.filter(is_active=True)
        self.assertGreaterEqual(rules.count(), 15)
        self.assertEqual({r.transaction_type.kind for r in rules if r.transaction_type},
                         {"reimbursement", "petty_cash", "cash_advance"})
        self.assertTrue(rules.filter(settlement="only").exists())
        self.assertEqual({r.department.name for r in rules if r.department}, set(
            Department.objects.values_list("name", flat=True)))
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
        call_command("load_demo_data", stdout=StringIO())
        self.assertEqual(list(ApprovalRule.objects.values_list("name", "priority").order_by("priority")), before)
        self.assertEqual(sum(r.steps.count() for r in ApprovalRule.objects.all()), steps)
