"""Category limits scoped by department / class / location, warning-only or blocking."""
from datetime import timedelta
from decimal import Decimal
from itertools import count

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from . import services
from .models import CategoryLimit, Department, ExpenseReport, Location, NsClass
from .policy import check, check_many
from .tests import BaseCase


class CategoryLimitScopeTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.sales = Department.objects.get(name="Sales")
        self.eng = Department.objects.get(name="Engineering")
        self.services = NsClass.objects.get(name="Services")
        self.hq = Location.objects.get(name="Headquarters")
        self.jakarta = Location.objects.get(name="Jakarta Office")
        self.general = self.limit(100)
        self.days_back = count(1)  # a different date per report, so the duplicate check stays quiet

    def limit(self, amount, blocking=False, departments=(), classes=(), locations=()):
        limit = CategoryLimit.objects.create(category=self.meals, currency=self.usd,
                                             max_amount=Decimal(amount), blocking=blocking)
        limit.departments.set(departments)
        limit.classes.set(classes)
        limit.locations.set(locations)
        return limit

    def report(self, amount, department=None, ns_class=None, location=None):
        e = self.employee
        e.department, e.ns_class, e.location = department, ns_class, location
        e.save()
        report = ExpenseReport.objects.create(employee=e, purpose="Limits")
        report.apply_employee_segments()
        report.save()
        day = timezone.localdate() - timedelta(days=next(self.days_back))
        report.lines.create(category=self.meals, amount=Decimal(amount), currency=self.usd, expense_date=day)
        return report

    # --- which limit applies ---------------------------------------------------
    def test_empty_scope_applies_to_everyone(self):
        for dep in (None, self.sales, self.eng):
            result = check(self.report("120", department=dep))
            self.assertEqual(len(result.warnings), 1)
            self.assertIn("over the Meals limit of 100.00 USD", result.warnings[0])
            self.assertEqual(result.errors, [])

    def test_scoped_limit_only_for_its_departments(self):
        self.limit(150, departments=[self.sales])
        self.assertEqual(check(self.report("120", department=self.sales)).warnings, [])  # 150 applies
        self.assertEqual(len(check(self.report("120", department=self.eng)).warnings), 1)  # general 100
        warning = check(self.report("160", department=self.sales)).warnings[0]
        self.assertIn("limit (Sales) of 150.00 USD", warning)

    def test_multiple_selection_matches_any(self):
        self.limit(150, departments=[self.sales, self.eng])
        self.assertEqual(check(self.report("120", department=self.eng)).warnings, [])
        self.assertEqual(check(self.report("120", department=self.sales)).warnings, [])

    def test_most_specific_wins(self):
        self.limit(150, departments=[self.sales])
        self.limit(80, departments=[self.sales], locations=[self.jakarta])
        self.assertIn("80.00 USD", check(self.report("90", self.sales, location=self.jakarta)).warnings[0])
        self.assertEqual(check(self.report("90", self.sales, location=self.hq)).warnings, [])  # Sales 150

    def test_all_three_dimensions_must_match(self):
        self.limit(500, departments=[self.sales], classes=[self.services], locations=[self.hq])
        self.assertEqual(check(self.report("300", self.sales, self.services, self.hq)).warnings, [])
        self.assertEqual(len(check(self.report("300", self.sales, None, self.hq)).warnings), 1)

    def test_tie_takes_the_lowest(self):
        self.limit(150, departments=[self.sales])
        self.limit(130, locations=[self.hq])
        self.assertIn("130.00 USD", check(self.report("140", self.sales, location=self.hq)).warnings[0])

    def test_other_currency_not_affected(self):
        self.general.delete()
        CategoryLimit.objects.create(category=self.meals, currency=self.eur, max_amount=Decimal("1"))
        self.assertEqual(check(self.report("500")).as_dict(), {"errors": [], "warnings": []})

    # --- warning only vs blocking --------------------------------------------
    def test_warning_only_still_submits(self):
        report = self.report("120")
        services.submit(report, self.emp_user)
        report.refresh_from_db()
        self.assertEqual(report.status, "pending_approval")

    def test_blocking_limit_stops_submission(self):
        self.general.blocking = True
        self.general.save()
        report = self.report("120")
        result = check(report)
        self.assertEqual(result.warnings, [])
        self.assertIn("over the Meals limit of 100.00 USD", result.errors[0])
        with self.assertRaisesMessage(ValidationError, "Reduce the amount to submit"):
            services.submit(report, self.emp_user)
        report.refresh_from_db()
        self.assertEqual(report.status, "draft")
        # at or under the limit is fine
        self.assertTrue(check(self.report("100")).ok)

    def test_specific_warning_overrides_general_block(self):
        self.general.blocking = True
        self.general.save()
        self.limit(150, departments=[self.sales])  # warning only, for Sales
        self.assertTrue(check(self.report("200", department=self.sales)).ok)
        self.assertFalse(check(self.report("200", department=self.eng)).ok)

    def test_blocked_on_the_web_page(self):
        self.general.blocking = True
        self.general.save()
        report = self.report("120")
        self.client.force_login(self.emp_user)
        self.client.post(reverse("expenses:select_employee"), {"employee": self.employee.pk})
        resp = self.client.post(reverse("expenses:report_submit", args=[report.pk]), follow=True)
        self.assertContains(resp, "over the Meals limit")
        report.refresh_from_db()
        self.assertEqual(report.status, "draft")

    def test_blocked_in_the_api(self):
        self.general.blocking = True
        self.general.save()
        report = self.report("120")
        api = APIClient()
        api.force_authenticate(self.emp_user)
        resp = api.post(f"/api/v1/reports/{report.pk}/submit/")
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("over the Meals limit", str(resp.data))

    def test_batch_check_queries_do_not_grow_with_limits(self):
        reports = [self.report("120", department=self.sales) for _ in range(3)]
        qs = ExpenseReport.objects.filter(pk__in=[r.pk for r in reports]).for_lists()
        batch = list(qs)
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as few:
            check_many(batch)
        for _ in range(10):
            self.limit(150, departments=[self.sales, self.eng], locations=[self.hq])
        batch = list(qs)
        with self.assertNumQueries(len(few.captured_queries)):
            check_many(batch)
