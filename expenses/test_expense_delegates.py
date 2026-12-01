"""Expense delegates: someone who enters (and submits) expense reports for an employee."""
from django.core.exceptions import PermissionDenied
from django.urls import reverse
from rest_framework.test import APIClient

from tenants.testing import switch

from . import services
from .models import ApprovalRule, ApprovalRuleStep, ExpenseReport
from .tests import BaseCase, User


class DelegateBase(BaseCase):
    """Sam (employee) made Eve his expense delegate. Eve has no employee record of her own."""

    def setUp(self):
        super().setUp()
        self.delegate = self.other_user                       # "Damar Galih"
        self.employee.expense_delegates.add(self.delegate)    # "Fakhri Hilmi"'s record
        self.client.force_login(self.delegate)

    def form_data(self, **extra):
        data = {"employee": self.employee.pk, "tran_date": "2026-11-20", "purpose": "Trip for Sam",
                "lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "0", "lines-MIN_NUM_FORMS": "0",
                "lines-MAX_NUM_FORMS": "1000", "lines-0-expense_date": "2026-11-19",
                "lines-0-category": self.meals.pk, "lines-0-currency": self.usd.pk, "lines-0-amount": "40",
                "lines-0-exchange_rate": "1"}
        data.update(extra)
        return data


class EnterOnBehalfTests(DelegateBase):
    def test_who_can_be_entered_for(self):
        self.assertEqual(list(services.enterable_employees(self.delegate)), [self.employee])
        self.assertTrue(services.acts_for(self.delegate, self.employee))
        self.assertFalse(services.acts_for(self.mgr_user, self.employee))

    def test_delegate_enters_report_for_employee(self):
        page = self.client.get("/").content.decode()
        self.assertEqual(page.count("New report"), 1)                          # one button, however many
        self.assertIn(f'<option value="{self.employee.pk}"', page)              # employee filter
        resp = self.client.post(reverse("expenses:report_create"), self.form_data())
        self.assertEqual(resp.status_code, 302, resp.content[:2000])
        report = ExpenseReport.objects.get()
        self.assertEqual((report.employee, report.entered_by, report.entered_on_behalf),
                         (self.employee, self.delegate, True))
        self.assertEqual(report.department, self.employee.department)        # the employee's segments
        detail = self.client.get(reverse("expenses:report_detail", args=[report.pk]))
        self.assertContains(detail, "expense delegate")
        self.assertContains(self.client.get("/"), "for Sam")

    def test_delegate_edits_and_submits_employee_can_too(self):
        report = self.make_report(entered_by=self.delegate)
        self.assertTrue(services.can_edit(self.delegate, report))
        self.assertTrue(services.can_edit(self.emp_user, report))
        services.submit(report, self.delegate)
        report.refresh_from_db()
        self.assertEqual(report.status, "pending_approval")
        self.assertTrue(services.can_approve(self.mgr_user, report))           # Sam's own approver

    def test_delegate_never_approves_what_they_entered(self):
        rule = ApprovalRule.objects.create(name="Eve approves", priority=1)
        ApprovalRuleStep.objects.create(rule=rule, approver_type="person", user=self.delegate)
        mine = self.make_report(entered_by=self.delegate)
        services.submit(mine, self.delegate)
        self.assertFalse(services.can_approve(self.delegate, mine))
        self.assertNotIn(mine, services.reports_awaiting(self.delegate))
        other = self.make_report(entered_by=self.emp_user)                      # entered by Sam himself
        services.submit(other, self.emp_user)
        self.assertTrue(services.can_approve(self.delegate, other))

    def test_others_cannot_enter_or_edit(self):
        report = self.make_report(entered_by=self.emp_user)
        stranger = User.objects.create_user("x@example.com", "x@example.com", "pw")
        self.assertFalse(services.can_edit(stranger, report))
        with self.assertRaises(PermissionDenied):
            services.submit(report, stranger)
        self.client.force_login(stranger)
        self.assertEqual(self.client.get(reverse("expenses:report_edit", args=[report.pk])).status_code, 404)

    def test_removing_the_delegation_removes_access(self):
        report = self.make_report(entered_by=self.emp_user)
        self.assertIn(report, services.visible_reports(self.delegate))
        self.employee.expense_delegates.remove(self.delegate)
        self.assertNotIn(report, services.visible_reports(self.delegate))
        self.assertFalse(services.can_edit(self.delegate, report))

    def test_delegate_gets_the_employees_status_emails(self):
        from .notifications import recipients
        report = self.make_report(entered_by=self.delegate)
        self.assertEqual(set(recipients("returned", report)), {"employee@example.com", self.delegate.email})


class DelegateAPITests(DelegateBase):
    def test_me_and_create_for_employee(self):
        api = APIClient()
        api.force_authenticate(self.delegate)
        me = api.get("/api/v1/me/").data
        self.assertEqual([e["id"] for e in me["can_enter_for"]], [self.employee.pk])
        resp = api.post("/api/v1/reports/", {
            "employee": self.employee.pk, "tran_date": "2026-11-20", "purpose": "API for Sam",
            "lines": [{"expense_date": "2026-11-19", "category": self.meals.pk, "currency": self.usd.pk,
                       "amount": "10"}]}, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["entered_by"]["id"], self.delegate.pk)
        listed = api.get("/api/v1/reports/").data
        rows = listed["results"] if isinstance(listed, dict) else listed
        self.assertEqual([r["id"] for r in rows], [resp.data["id"]])
        self.assertEqual(api.post(f"/api/v1/reports/{resp.data['id']}/submit/").status_code, 200)


class SetupTests(DelegateBase):
    def test_admin_sets_delegates_on_employee(self):
        admin = User.objects.create_superuser("root", "root@example.com", "pw")
        self.client.force_login(admin)
        switch(self.client, self.tenant)
        self.employee.expense_delegates.clear()
        url = reverse("expenses:setup_edit", args=["employees", self.employee.pk])
        self.assertContains(self.client.get(url), "Expense delegates")
        resp = self.client.post(url, {"user": self.emp_user.pk, "expense_delegates": [self.delegate.pk]})
        self.assertEqual(resp.status_code, 302, resp.content[:1500])
        self.assertEqual(list(self.employee.expense_delegates.all()), [self.delegate])


class ManyEmployeesTests(DelegateBase):
    """A delegate with their own record who enters for several people: one button, a choice on the form."""

    def setUp(self):
        super().setUp()
        from .models import Employee
        self.alex = Employee.objects.get(user=self.mgr_user)
        self.alex.expense_delegates.add(self.emp_user)          # Sam enters for Alex too
        self.client.force_login(self.emp_user)
        self.client.post(reverse("expenses:select_employee"), {"employee": self.employee.pk})

    def test_form_offers_self_and_delegators(self):
        page = self.client.get("/").content.decode()
        self.assertEqual(page.count("New report"), 1)
        form = self.client.get(reverse("expenses:report_create")).context["form"]
        self.assertEqual(set(form.fields["employee"].queryset), {self.employee, self.alex})
        self.assertEqual(form["employee"].value(), self.employee.pk)            # yourself by default

    def test_filter_by_employee(self):
        own = self.make_report()
        for_alex = ExpenseReport.objects.create(employee=self.alex, purpose="For Alex", entered_by=self.emp_user)
        everyone = {r.pk for r in self.client.get("/").context["reports"]}
        self.assertEqual(everyone, {own.pk, for_alex.pk})
        only_alex = {r.pk for r in self.client.get("/", {"for": self.alex.pk}).context["reports"]}
        self.assertEqual(only_alex, {for_alex.pk})


class FormRedisplayTests(DelegateBase):
    def test_form_with_errors_and_a_new_receipt_is_shown_again(self):
        """Regression: a new line's receipt has no saved line yet, so it cannot be linked (NoReverseMatch)."""
        from django.core.files.uploadedfile import SimpleUploadedFile

        from .test_receipts import photo

        data = self.form_data(purpose="")                                       # invalid: purpose missing
        data["lines-0-receipt"] = SimpleUploadedFile("taxi.jpg", photo(size=(40, 30)), content_type="image/jpeg")
        resp = self.client.post(reverse("expenses:report_create"), data)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Attach again")
        self.assertFalse(ExpenseReport.objects.exists())
