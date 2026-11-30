"""
Query-count guards: the number of database queries a page needs must not grow
with the number of reports shown. Each test renders a page with a small and a
larger data set and compares the counts.
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from netsuite import client as ns_client
from netsuite.client import MockNetSuiteClient
from netsuite.sync import pull_reference_data

from .models import CategoryLimit, Currency, Employee, ExpenseCategory, ExpenseReport
from tenants.testing import TenantTestCase, grant_permissions  # noqa: F401

User = get_user_model()


@override_settings(EXPENSE_MAX_AGE_DAYS=0, EMAIL_NOTIFICATIONS=False)
class QueryCountTests(TenantTestCase):
    def setUp(self):
        ns_client.reset_clients()
        self.mgr = User.objects.create_user("alex", "manager@example.com", "pw")
        self.emp = User.objects.create_user("sam", "employee@example.com", "pw")
        self.staff = User.objects.create_user("rina", "staff@example.com", "pw")
        self.fin = User.objects.create_user("fin", "fin@example.com", "pw")
        grant_permissions(self.fin, Permission.objects.get(codename="sync_expensereport"))
        from tenants.testing import restrict
        self.fin = restrict(self.fin, "none")       # role restriction None: sees every report
        pull_reference_data(client=MockNetSuiteClient())
        self.sam = Employee.objects.get(user=self.emp, subsidiary__ns_id="1")
        self.meals = ExpenseCategory.objects.get(name="Meals")
        self.meals.requires_receipt = False
        self.meals.save()
        self.usd, self.eur = Currency.objects.get(symbol="USD"), Currency.objects.get(symbol="EUR")
        CategoryLimit.objects.create(category=self.meals, currency=self.usd, max_amount=Decimal("100"))
        self.n = 0

    def add_reports(self, count, status="pending_approval"):
        for _ in range(count):
            self.n += 1
            r = ExpenseReport.objects.create(employee=self.sam, purpose=f"Trip {self.n}", status=status)
            r.apply_employee_segments()
            r.save()
            r.lines.create(category=self.meals, amount=Decimal(50 + self.n), currency=self.usd)
            r.lines.create(category=self.meals, amount=Decimal("30"), currency=self.eur, exchange_rate=Decimal("1.1"))
            r.lines.create(category=self.meals, amount=Decimal("150"), currency=self.usd)  # over the limit

    def web(self, user, employee=None):
        from django.test import Client
        c = Client()
        c.force_login(user)
        if employee:
            c.post("/subsidiary/", {"employee": employee.pk})
        return c

    def count(self, client, url, **kw):
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(url, **kw)
        self.assertEqual(resp.status_code, 200, url)
        return len(ctx.captured_queries)

    def assert_flat(self, label, make_client, url, status="pending_approval", **kw):
        self.add_reports(5, status)
        small = self.count(make_client(), url, **kw)
        self.add_reports(20, status)
        large = self.count(make_client(), url, **kw)
        print(f"\n  {label}: {small} queries for 5 reports, {large} for 25")
        self.assertEqual(small, large, f"{label}: query count grows with the number of reports")

    def test_approval_queue_manager(self):
        self.assert_flat("approval queue (manager)", lambda: self.web(self.mgr), "/approvals/")

    def test_approval_queue_finance(self):
        self.assert_flat("approval queue (finance)", lambda: self.web(self.fin), "/approvals/")

    def test_my_reports(self):
        self.assert_flat("my reports", lambda: self.web(self.emp, self.sam), "/", status="draft")

    def test_team_reports(self):
        self.assert_flat("team reports (manager)", lambda: self.web(self.mgr), "/team/")

    def test_api_approvals(self):
        def api():
            c = APIClient()
            c.force_authenticate(User.objects.get(pk=self.mgr.pk))  # fresh user, as in a real request
            return c
        self.assert_flat("API approvals list", api, "/api/v1/reports/?scope=approvals")

    def test_lists_are_paginated(self):
        self.add_reports(60)
        resp = self.web(self.mgr).get("/approvals/")
        self.assertEqual(len(resp.context["reports"]), 50)
        self.assertContains(resp, "1–50 of 60")
        resp = self.web(self.mgr).get("/approvals/?page=2")
        self.assertEqual(len(resp.context["reports"]), 10)
        resp = self.web(self.mgr).get("/team/?status=pending_approval&page=2")
        self.assertEqual(len(resp.context["reports"]), 10)
        self.assertContains(resp, "status=pending_approval&amp;page=1")   # filters kept in links
