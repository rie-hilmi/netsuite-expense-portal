"""Header custom fields as conditions in approval rules and category limits."""
from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone

from . import custom_fields as cf
from .models import ApproverType, CategoryLimit, CustomField, CustomFieldOption, ExpenseReport
from .policy import check
from .test_approval_rules import RulesBase
from .tests import BaseCase


def project_field():
    field = CustomField.objects.create(scope="header", label="Project", key="project", field_type="list")
    CustomFieldOption.objects.create(field=field, value="P1", label="Project One")
    CustomFieldOption.objects.create(field=field, value="P2", label="Project Two")
    CustomField.objects.create(scope="header", label="Billable", key="billable", field_type="checkbox")
    return field


class HelperTests(BaseCase):
    def test_match_and_cover(self):
        self.assertTrue(cf.conditions_match({}, {}))
        self.assertTrue(cf.conditions_match({"project": ["P1", "p2"]}, {"project": {"id": "P2", "label": "x"}}))
        self.assertFalse(cf.conditions_match({"project": ["P1"]}, {"project": {"id": "P2"}}))
        self.assertFalse(cf.conditions_match({"project": ["P1"]}, {}))
        self.assertTrue(cf.conditions_match({"billable": ["yes"]}, {"billable": True}))
        self.assertTrue(cf.conditions_match({"code": ["ABC"]}, {"code": " abc "}))
        self.assertTrue(cf.conditions_cover({"project": ["P1", "P2"]}, {"project": ["P1"]}))
        self.assertFalse(cf.conditions_cover({"project": ["P1"]}, {"project": ["P1", "P2"]}))
        self.assertFalse(cf.conditions_cover({"project": ["P1"]}, {}))
        self.assertTrue(cf.conditions_cover({}, {"project": ["P1"]}))

    def test_describe(self):
        project_field()
        self.assertEqual(cf.describe_conditions({"project": ["P1", "P2"], "billable": ["yes"]}),
                         "Project: Project One, Project Two · Billable: yes")


class RuleConditionTests(RulesBase):
    def setUp(self):
        super().setUp()
        project_field()

    def report_with(self, values, amount="100"):
        report = ExpenseReport.objects.create(employee=self.rina, purpose="Trip", transaction_type=self.reimb,
                                              custom_values=values)
        report.lines.create(category=self.meals, amount=Decimal(amount), currency=self.usd)
        return report

    def test_rule_by_project(self):
        from . import routing

        p1_rule = self.rule("Project One", 10, [{"approver_type": ApproverType.PERSON, "user": self.p1}],
                            custom_conditions={"project": ["P1"]})
        self.assertEqual(routing.match_rule(self.report_with({"project": {"id": "P1", "label": "Project One"}})),
                         p1_rule)
        self.assertIsNone(routing.match_rule(self.report_with({"project": {"id": "P2", "label": "Project Two"}})))
        self.assertIsNone(routing.match_rule(self.report_with({})))

    def test_shadowing_respects_conditions(self):
        from .admin import describe_conditions, shadowed_by

        broad = self.rule("Any project", 10, [{"approver_type": ApproverType.SUPERVISOR}])
        narrow = self.rule("P1", 20, [{"approver_type": ApproverType.SUPERVISOR}], custom_conditions={"project": ["P1"]})
        self.assertEqual(shadowed_by(narrow), broad)
        self.assertIsNone(shadowed_by(broad))
        self.assertIn("Project: Project One", describe_conditions(narrow))

    def test_rule_form_and_tester(self):
        from django.contrib.auth import get_user_model
        from tenants.models import Membership

        admin = get_user_model().objects.create_user("adm", "adm@example.com", "pw")
        Membership.objects.filter(user=admin).update(is_admin=True)
        self.client.force_login(admin)
        url = reverse("expenses:setup_add", args=["approval-rules"])
        r = self.client.get(url)
        self.assertContains(r, "cond__project")
        r = self.client.post(url, {
            "name": "P2 rule", "priority": "5", "is_active": "on", "settlement": "any",
            "cond__project": ["P2"], "cond__billable": "yes",
            "steps-TOTAL_FORMS": "1", "steps-INITIAL_FORMS": "0", "steps-MIN_NUM_FORMS": "1",
            "steps-MAX_NUM_FORMS": "1000", "steps-0-sequence": "1", "steps-0-approver_type": "supervisor",
            "steps-0-supervisor_level": "1"})
        self.assertEqual(r.status_code, 302, r.content[:2000])
        from .models import ApprovalRule

        rule = ApprovalRule.objects.get(name="P2 rule")
        self.assertEqual(rule.custom_conditions, {"project": ["P2"], "billable": ["yes"]})
        r = self.client.get(reverse("expenses:approval_rules"), {
            "employee": self.rina.pk, "amount": "10", "cond__project": "P2", "cond__billable": "on"})
        self.assertContains(r, "Rule: <strong>P2 rule</strong>")
        r = self.client.get(reverse("expenses:approval_rules"), {"employee": self.rina.pk, "amount": "10",
                                                                 "cond__project": "P1"})
        self.assertNotContains(r, "Rule: <strong>P2 rule</strong>")


class LimitConditionTests(BaseCase):
    def setUp(self):
        super().setUp()
        project_field()
        CategoryLimit.objects.create(category=self.meals, currency=self.usd, max_amount=Decimal("100"))
        CategoryLimit.objects.create(category=self.meals, currency=self.usd, max_amount=Decimal("300"),
                                     custom_conditions={"project": ["P1"]})

    def report(self, values, amount):
        report = ExpenseReport.objects.create(employee=self.employee, purpose="Limits", custom_values=values)
        report.lines.create(category=self.meals, amount=Decimal(amount), currency=self.usd,
                            expense_date=timezone.localdate() - timedelta(days=1))
        return report

    def test_more_specific_limit_for_the_project(self):
        self.assertEqual(check(self.report({"project": {"id": "P1"}}, "200")).warnings, [])
        warning = check(self.report({"project": {"id": "P2"}}, "200")).warnings[0]
        self.assertIn("limit of 100.00 USD", warning)
        warning = check(self.report({"project": {"id": "P1"}}, "350")).warnings[0]
        self.assertIn("Project: Project One", warning)
