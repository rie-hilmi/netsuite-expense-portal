"""Configurable approval rules: matching, chains, step-by-step approval, admin tools."""
import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core import mail
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from netsuite import client as ns_client
from netsuite.client import MockNetSuiteClient
from netsuite.sync import pull_reference_data

from . import routing, services
from tenants.testing import TenantTestCase, grant_permissions  # noqa: F401

from .models import (
    ApprovalDelegation, ApprovalGroup, ApprovalRule, ApprovalRuleStep, ApproverType, Currency, Department, Employee,
    ExpenseCategory, ExpenseReport, ExpenseTransactionType,
)

User = get_user_model()


@override_settings(EXPENSE_MAX_AGE_DAYS=0)
class RulesBase(TenantTestCase):
    """
    Hierarchy from the mock: alex (manager) <- sam <- rina. Sam and Rina are in Sales ("Department A").
    p1 / p2 are named approvers outside the hierarchy (no employee record).
    """

    def setUp(self):
        ns_client.reset_clients()
        self.alex = User.objects.create_user("alex", "manager@example.com", "pw")
        self.sam_u = User.objects.create_user("sam", "employee@example.com", "pw")
        self.rina_u = User.objects.create_user("rina", "staff@example.com", "pw")
        self.p1 = User.objects.create_user("p1", "p1@example.com", "pw", first_name="Person", last_name="One")
        self.p2 = User.objects.create_user("p2", "p2@example.com", "pw", first_name="Person", last_name="Two")
        pull_reference_data(client=MockNetSuiteClient())
        self.sam = Employee.objects.get(user=self.sam_u, subsidiary__ns_id="1")
        self.rina = Employee.objects.get(user=self.rina_u)
        self.dept_a = Department.objects.get(name="Sales")
        self.dept_b = Department.objects.get(name="Engineering")
        self.reimb = ExpenseTransactionType.objects.get(kind="reimbursement")
        self.petty = ExpenseTransactionType.objects.get(kind="petty_cash")
        self.meals = ExpenseCategory.objects.get(name="Meals")
        self.meals.requires_receipt = False
        self.meals.save()
        self.usd = Currency.objects.get(symbol="USD")

    def rule(self, name, priority, steps, **conditions):
        rule = ApprovalRule.objects.create(name=name, priority=priority, **conditions)
        for n, step in enumerate(steps, start=1):
            ApprovalRuleStep.objects.create(rule=rule, sequence=n, **step)
        return rule

    def submit(self, employee=None, user=None, amount="100", ttype=None):
        employee, user = employee or self.rina, user or self.rina_u
        report = ExpenseReport.objects.create(employee=employee, purpose="Trip", transaction_type=ttype or self.reimb)
        report.lines.create(category=self.meals, amount=Decimal(amount), currency=self.usd)
        services.submit(report, user)
        return ExpenseReport.objects.get(pk=report.pk)

    def fresh(self, report):
        return ExpenseReport.objects.get(pk=report.pk)


class ExampleRulesTests(RulesBase):
    """The two examples: Reimbursement in Dept A -> P1 then P2; in Dept B -> P1 only."""

    def setUp(self):
        super().setUp()
        person = ApproverType.PERSON
        self.rule_a = self.rule("Reimbursement, Department A", 10,
                                [{"approver_type": person, "user": self.p1}, {"approver_type": person, "user": self.p2}],
                                department=self.dept_a, transaction_type=self.reimb)
        self.rule_b = self.rule("Reimbursement, Department B", 20, [{"approver_type": person, "user": self.p1}],
                                department=self.dept_b, transaction_type=self.reimb)

    def test_department_a_goes_to_p1_then_p2(self):
        report = self.submit()                                           # Rina, Sales
        self.assertEqual([s.label for s in report.approval_steps.all()], ["Person One", "Person Two"])
        self.assertEqual(mail.outbox[-1].to, ["p1@example.com"])
        self.assertEqual(services.approval_role(self.p1, report), "Named approver (step 1 of 2)")
        self.assertFalse(services.can_approve(self.p2, report))          # not their turn yet
        self.assertFalse(services.can_approve(self.sam_u, report))       # supervisor isn't in this chain
        self.assertIn(report, services.reports_awaiting(self.p1))
        self.assertNotIn(report, services.reports_awaiting(self.p2))
        self.assertIn(report, services.visible_reports(self.p2))         # named later in the chain

        services.approve(report, self.p1)
        report = self.fresh(report)
        self.assertEqual(report.status, "pending_approval")
        self.assertEqual(mail.outbox[-1].to, ["p2@example.com"])          # next step notified
        self.assertEqual(services.pending_with(report), ["Person Two"])
        self.assertEqual(services.approval_role(self.p2, report), "Named approver (step 2 of 2)")
        self.assertIn(report, services.reports_awaiting(self.p2))
        self.assertNotIn(report, services.reports_awaiting(self.p1))

        services.approve(report, self.p2)
        report = self.fresh(report)
        self.assertEqual((report.status, report.approved_by, report.sync_status), ("approved", self.p2, "sent"))
        steps = list(report.approval_steps.all())
        self.assertEqual([(s.status, s.acted_by) for s in steps], [("approved", self.p1), ("approved", self.p2)])
        reasons = list(report.history.values_list("history_change_reason", flat=True))
        self.assertTrue(any("approval rule: Reimbursement, Department A" in (r or "") for r in reasons))
        self.assertTrue(any((r or "").startswith("Approved step 1 of 2") for r in reasons))

    def test_department_b_goes_to_p1_only(self):
        Employee.objects.filter(pk=self.rina.pk).update(department=self.dept_b)
        self.rina.refresh_from_db()
        report = self.submit()
        self.assertEqual([s.label for s in report.approval_steps.all()], ["Person One"])
        self.assertEqual(services.approval_role(self.p1, report), "Named approver")
        services.approve(report, self.p1)
        self.assertEqual(self.fresh(report).status, "approved")

    def test_no_match_keeps_the_default_routing(self):
        report = self.submit(ttype=self.petty)                           # Petty Cash: no rule
        self.assertFalse(report.approval_steps.exists())
        self.assertEqual(services.approval_role(self.sam_u, report), "Direct supervisor")
        self.assertFalse(services.can_approve(self.p1, report))

    def test_reject_at_step_two_restarts_from_step_one(self):
        report = self.submit()
        services.approve(report, self.p1)
        services.reject(self.fresh(report), self.p2, "Missing receipts")
        report = self.fresh(report)
        self.assertEqual((report.status, report.is_returned), ("draft", True))
        services.submit(report, self.rina_u)
        report = self.fresh(report)
        self.assertEqual([s.status for s in report.approval_steps.all()], ["pending", "pending"])
        self.assertTrue(services.can_approve(self.p1, report))

    def test_rule_changes_do_not_affect_reports_in_progress(self):
        report = self.submit()
        self.rule_a.steps.filter(sequence=2).delete()                    # admin removes P2
        self.rule_a.is_active = False
        self.rule_a.save()
        services.approve(report, self.p1)
        report = self.fresh(report)
        self.assertEqual(report.status, "pending_approval")              # still needs P2 (original chain)
        self.assertTrue(services.can_approve(self.p2, report))
        new = self.submit()                                              # new submissions use the new rules
        self.assertFalse(new.approval_steps.exists())

    def test_delegation_and_finance_on_steps(self):
        today = timezone.localdate()
        ApprovalDelegation.objects.create(delegator=self.p1, delegate=self.alex, start_date=today, end_date=today)
        report = self.submit()
        self.assertEqual(services.approval_role(self.alex, report), "Delegated by Person One (step 1 of 2)")
        self.assertIn("manager@example.com", mail.outbox[-1].to)          # delegate notified too
        services.approve(report, self.alex)
        step = report.approval_steps.get(sequence=1)
        self.assertEqual((step.acted_by, step.acted_on_behalf_of), (self.alex, self.p1))
        fin = User.objects.create_user("fin", "fin@example.com", "pw")
        ApprovalGroup.finance().members.add(fin)
        fin = User.objects.get(pk=fin.pk)
        # Step 2 names P2: Finance cannot step in while P2 is available (no override).
        self.assertEqual(services.approval_role(fin, self.fresh(report)), "")
        self.assertTrue(services.can_approve(self.p2, self.fresh(report)))

    def test_unavailable_named_approver_goes_to_finance(self):
        self.p1.is_active = False
        self.p1.save()
        report = self.submit()
        fin = User.objects.create_user("fin", "fin@example.com", "pw")
        ApprovalGroup.finance().members.add(fin)
        fin = User.objects.get(pk=fin.pk)
        self.assertEqual(services.pending_with(report), ["Finance"])
        self.assertEqual(services.approval_role(fin, report), "Finance: no approver available (step 1 of 2)")


class RuleMatchingTests(RulesBase):
    def test_priority_first_match_and_conditions(self):
        sup = {"approver_type": ApproverType.SUPERVISOR}
        big = self.rule("Large claims", 5, [sup, {"approver_type": ApproverType.PERSON, "user": self.p2}],
                        min_amount=Decimal("1000"))
        general = self.rule("Sales", 10, [{"approver_type": ApproverType.PERSON, "user": self.p1}],
                            department=self.dept_a)
        self.rule("Inactive", 1, [sup], is_active=False)
        self.assertEqual(self.submit(amount="50").approval_steps.first().rule, general)
        self.assertEqual(self.submit(amount="1500").approval_steps.first().rule, big)
        settle_only = self.rule("Settlements", 2, [sup], settlement=ApprovalRule.Settlement.ONLY)
        report = ExpenseReport(employee=self.rina, transaction_type=self.reimb)
        report.apply_employee_segments()
        self.assertNotEqual(routing.match_rule(report, Decimal("50")), settle_only)
        report.is_settlement = True
        self.assertEqual(routing.match_rule(report, Decimal("50")), settle_only)

    def test_step_threshold_self_approval_and_duplicates(self):
        sup, person = ApproverType.SUPERVISOR, ApproverType.PERSON
        self.rule("Sales", 10, [
            {"approver_type": sup},                                          # Sam (Rina's supervisor)
            {"approver_type": person, "user": self.sam_u},                   # Sam again -> skipped
            {"approver_type": person, "user": self.p2, "min_amount": Decimal("500")},  # only above 500
        ], department=self.dept_a)
        report = self.submit(amount="100")
        steps = list(report.approval_steps.all())
        self.assertEqual([s.status for s in steps], ["pending", "skipped", "skipped"])
        self.assertEqual(steps[1].note, "Same approver as the previous step")
        self.assertIn("Only needed above 500.00", steps[2].note)
        services.approve(report, self.sam_u)
        self.assertEqual(self.fresh(report).status, "approved")         # one approval was enough

        # the named approver submits their own report -> their supervisor approves instead
        sam_report = self.submit(employee=self.sam, user=self.sam_u, amount="600")
        steps = list(sam_report.approval_steps.all())
        self.assertEqual(steps[1].approver_type, "supervisor")
        self.assertIn("their supervisor approves instead", steps[1].note)
        self.assertEqual(steps[1].status, "skipped")                     # = step 1's approver (Alex)

    def test_all_steps_skipped_keeps_one(self):
        self.rule("Sales", 10, [{"approver_type": ApproverType.PERSON, "user": self.p1,
                                 "min_amount": Decimal("1000")}], department=self.dept_a)
        report = self.submit(amount="10")
        step = report.approval_steps.get()
        self.assertEqual((step.status, step.note), ("pending", "At least one approval is always required"))

    def test_group_and_supervisor_levels(self):
        group = ApprovalGroup.objects.create(name="Controllers")
        group.members.add(self.p1, self.p2, self.rina_u)
        self.rule("Sales", 10, [{"approver_type": ApproverType.SUPERVISOR, "supervisor_level": 2},
                                {"approver_type": ApproverType.GROUP, "group": group}], department=self.dept_a)
        report = self.submit()                                           # Rina: level 2 = Alex
        self.assertEqual(services.approval_role(self.alex, report), "Supervisor level 2 (step 1 of 2)")
        self.assertFalse(services.can_approve(self.sam_u, report))
        services.approve(report, self.alex)
        report = self.fresh(report)
        self.assertEqual(services.pending_with(report), ["Controllers"])
        # one e-mail per approver (personal Approve / Reject links); not Rina (author)
        self.assertEqual(sorted(a for m in mail.outbox[-2:] for a in m.to), ["p1@example.com", "p2@example.com"])
        self.assertFalse(services.can_approve(self.rina_u, report))
        self.assertEqual(services.approval_role(self.p2, report), "Controllers member (step 2 of 2)")
        services.approve(report, self.p2)                                # any one member is enough
        self.assertEqual(self.fresh(report).status, "approved")

    def test_empty_group_goes_to_finance(self):
        ApprovalGroup.finance().members.add(User.objects.create_user("fin", "fin@example.com", "pw"))
        group = ApprovalGroup.objects.create(name="Empty")
        self.rule("Sales", 10, [{"approver_type": ApproverType.GROUP, "group": group}], department=self.dept_a)
        report = self.submit()
        self.assertEqual(services.pending_with(report), ["Finance"])

    def test_reminders_follow_the_current_step(self):
        self.rule("Sales", 10, [{"approver_type": ApproverType.PERSON, "user": self.p1},
                                {"approver_type": ApproverType.PERSON, "user": self.p2}], department=self.dept_a)
        report = self.submit()
        ExpenseReport.objects.filter(pk=report.pk).update(submitted_at=timezone.now() - datetime.timedelta(days=4))
        self.assertEqual(services.send_approval_reminders(), 1)
        self.assertEqual(mail.outbox[-1].to, ["p1@example.com"])
        services.approve(self.fresh(report), self.p1)                    # step 2 starts: clock restarts
        self.assertEqual(services.send_approval_reminders(), 0)
        later = timezone.now() + datetime.timedelta(days=3, minutes=1)
        self.assertEqual(services.send_approval_reminders(now=later), 1)
        self.assertEqual(mail.outbox[-1].to, ["p2@example.com"])


class AdminToolsTests(RulesBase):
    def setUp(self):
        super().setUp()
        # The Django admin is for the system owner only (superusers)
        self.admin = User.objects.create_superuser("fin", "fin@example.com", "pw")
        grant_permissions(self.admin, *Permission.objects.filter(
            content_type__app_label="expenses", content_type__model__in=["approvalrule", "approvalrulestep",
                                                                         "approvalgroup"]))

    def test_shadowed_rule_warning(self):
        from .admin import shadowed_by
        broad = self.rule("All Sales", 10, [{"approver_type": ApproverType.SUPERVISOR}], department=self.dept_a)
        narrow = self.rule("Sales reimbursements", 20, [{"approver_type": ApproverType.SUPERVISOR}],
                           department=self.dept_a, transaction_type=self.reimb)
        other = self.rule("Engineering", 30, [{"approver_type": ApproverType.SUPERVISOR}], department=self.dept_b)
        self.assertEqual(shadowed_by(narrow), broad)
        self.assertIsNone(shadowed_by(broad))
        self.assertIsNone(shadowed_by(other))
        page = self.client_for(self.admin).get("/approval-rules/")
        self.assertContains(page, "Never used")

    def client_for(self, user):
        c = Client()
        c.force_login(user)
        return c

    def test_tester_and_permissions(self):
        self.rule("Reimbursement, Department A", 10,
                  [{"approver_type": ApproverType.PERSON, "user": self.p1},
                   {"approver_type": ApproverType.PERSON, "user": self.p2}],
                  department=self.dept_a, transaction_type=self.reimb)
        page = self.client_for(self.admin).get("/approval-rules/", {
            "employee": self.rina.pk, "transaction_type": self.reimb.pk, "amount": "100"})
        self.assertContains(page, "Rule: <strong>Reimbursement, Department A</strong>", html=True)
        self.assertContains(page, "Person One")
        self.assertContains(page, "Person Two")
        page = self.client_for(self.admin).get("/approval-rules/", {
            "employee": self.rina.pk, "transaction_type": self.petty.pk, "amount": "100"})
        self.assertContains(page, "Rule: <strong>Default</strong>", html=True)
        self.assertContains(page, "Sam Employee")
        self.assertEqual(self.client_for(self.rina_u).get("/approval-rules/").status_code, 403)

    def test_admin_requires_at_least_one_step(self):
        c = self.client_for(self.admin)
        resp = c.post("/admin/expenses/approvalrule/add/", {
            "name": "No steps", "priority": 5, "is_active": "on", "settlement": "any",
            "steps-TOTAL_FORMS": 0, "steps-INITIAL_FORMS": 0, "steps-MIN_NUM_FORMS": 1, "steps-MAX_NUM_FORMS": 1000})
        self.assertFalse(ApprovalRule.objects.filter(name="No steps").exists())
        self.assertContains(resp, "Please submit at least 1 form")


class ChainAPIAndPerformanceTests(RulesBase):
    def test_api_shows_the_chain(self):
        self.rule("Sales", 10, [{"approver_type": ApproverType.PERSON, "user": self.p1},
                                {"approver_type": ApproverType.PERSON, "user": self.p2}], department=self.dept_a)
        report = self.submit()
        api = APIClient()
        api.force_authenticate(self.p1)
        data = api.get(f"/api/v1/reports/{report.pk}/").data
        self.assertEqual([(s["label"], s["status"], s["current"]) for s in data["approval_chain"]],
                         [("Person One", "pending", True), ("Person Two", "pending", False)])
        self.assertEqual(data["my_approval_role"], "Named approver (step 1 of 2)")
        self.assertEqual(api.post(f"/api/v1/reports/{report.pk}/approve/").data["status"], "pending_approval")
        chain = api.get(f"/api/v1/reports/{report.pk}/").data["approval_chain"]
        self.assertEqual([(s["status"], s["current"]) for s in chain], [("approved", False), ("pending", True)])

    def test_approval_queue_queries_stay_flat(self):
        self.rule("Sales", 10, [{"approver_type": ApproverType.PERSON, "user": self.p1},
                                {"approver_type": ApproverType.SUPERVISOR}], department=self.dept_a)
        def count():
            c = Client()
            c.force_login(self.p1)
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(c.get("/approvals/").status_code, 200)
            return len(ctx.captured_queries)
        for _ in range(3):
            self.submit()
        small = count()
        for _ in range(12):
            self.submit()
        self.assertEqual(count(), small)
