from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from netsuite import client as ns_client
from netsuite.client import MockNetSuiteClient
from netsuite.exceptions import NetSuiteError
from netsuite.sync import build_expense_report_payload, pull_reference_data, push_expense_report

from . import services
from .models import Currency, Employee, ExpenseCategory, ExpenseReport, SyncLog

User = get_user_model()


class BaseCase(TestCase):
    def setUp(self):
        ns_client._mock_singleton = None
        self.emp_user = User.objects.create_user("sam", "employee@example.com", "pw")
        self.mgr_user = User.objects.create_user("alex", "manager@example.com", "pw")
        self.other_user = User.objects.create_user("eve", "eve@example.com", "pw")
        pull_reference_data(client=MockNetSuiteClient())
        self.employee = Employee.objects.get(user=self.emp_user)
        self.usd = Currency.objects.get(symbol="USD")
        self.eur = Currency.objects.get(symbol="EUR")
        self.meals = ExpenseCategory.objects.get(name="Meals")
        self.meals.requires_receipt = False
        self.meals.save()

    def make_report(self, **kw):
        report = ExpenseReport.objects.create(
            employee=self.employee, purpose="Client visit", subsidiary=self.employee.subsidiary,
            department=self.employee.department, **kw
        )
        report.lines.create(category=self.meals, amount=Decimal("100.00"), currency=self.usd, memo="Dinner")
        report.lines.create(category=self.meals, amount=Decimal("50.00"), currency=self.eur,
                            exchange_rate=Decimal("1.1"), memo="Lunch")
        return report


class ReferenceSyncTests(BaseCase):
    def test_reference_data_and_user_linking(self):
        self.assertEqual(self.employee.supervisor.user, self.mgr_user)
        self.assertEqual(self.employee.currency, self.usd)
        self.assertFalse(hasattr(self.other_user, "employee"))
        self.assertTrue(SyncLog.objects.filter(kind="pull_reference", success=True).exists())


class WorkflowTests(BaseCase):
    def test_total_uses_exchange_rate(self):
        self.assertEqual(self.make_report().total, Decimal("155.00"))

    def test_submit_requires_lines_and_receipts(self):
        empty = ExpenseReport.objects.create(employee=self.employee, purpose="x")
        with self.assertRaises(ValidationError):
            services.submit(empty, self.emp_user)
        lodging = ExpenseCategory.objects.get(name="Lodging")  # requires receipt
        empty.lines.create(category=lodging, amount=Decimal("10"), currency=self.usd)
        with self.assertRaisesMessage(ValidationError, "receipt is required"):
            services.submit(empty, self.emp_user)

    @override_settings(NETSUITE={**__import__("django.conf").conf.settings.NETSUITE, "SYNC_ON_APPROVE": False})
    def test_only_supervisor_can_approve_and_not_self(self):
        report = self.make_report()
        services.submit(report, self.emp_user)
        self.assertFalse(services.can_approve(self.emp_user, report))
        self.assertFalse(services.can_approve(self.other_user, report))
        with self.assertRaises(PermissionDenied):
            services.approve(report, self.other_user)
        services.approve(report, self.mgr_user)
        self.assertEqual(report.status, ExpenseReport.Status.APPROVED)

    def test_finance_permission_can_approve_any(self):
        self.other_user.user_permissions.add(Permission.objects.get(codename="approve_any_expensereport"))
        self.other_user = User.objects.get(pk=self.other_user.pk)
        report = self.make_report()
        services.submit(report, self.emp_user)
        self.assertIn(report, services.reports_awaiting(self.other_user))

    def test_reject_requires_reason_and_allows_resubmit(self):
        report = self.make_report()
        services.submit(report, self.emp_user)
        with self.assertRaises(ValidationError):
            services.reject(report, self.mgr_user, "  ")
        services.reject(report, self.mgr_user, "Missing attendees")
        self.assertTrue(report.is_editable)
        services.submit(report, self.emp_user)
        self.assertEqual(report.status, ExpenseReport.Status.SUBMITTED)

    def test_approve_pushes_to_netsuite(self):
        report = self.make_report()
        services.submit(report, self.emp_user)
        services.approve(report, self.mgr_user)
        report.refresh_from_db()
        self.assertEqual(report.status, ExpenseReport.Status.SYNCED)
        self.assertTrue(report.ns_internal_id)
        self.assertTrue(report.ns_tran_id.startswith("EXP"))


class PushTests(BaseCase):
    def approved(self):
        report = self.make_report()
        report.status = ExpenseReport.Status.APPROVED
        report.save()
        return report

    def test_payload_mapping(self):
        payload = build_expense_report_payload(self.approved())
        self.assertEqual(payload["entity"], {"id": self.employee.ns_id})
        self.assertTrue(payload["supervisorApproval"])
        items = payload["expense"]["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[1]["currency"], {"id": self.eur.ns_id})
        self.assertEqual(items[1]["foreignAmount"], 50.0)
        self.assertEqual(items[1]["amount"], 55.0)
        self.assertEqual(items[0]["department"], {"id": self.employee.department.ns_id})

    def test_push_is_idempotent(self):
        client = MockNetSuiteClient()
        report = push_expense_report(self.approved(), client=client)
        first_id = report.ns_internal_id
        push_expense_report(report, client=client)
        self.assertEqual(report.ns_internal_id, first_id)
        self.assertEqual(len(client.records), 1)

    def test_push_failure_is_recorded(self):
        client = MockNetSuiteClient()
        report = self.approved()
        with mock.patch.object(client, "upsert_record", side_effect=NetSuiteError("Invalid category")):
            with self.assertRaises(NetSuiteError):
                push_expense_report(report, client=client)
        report.refresh_from_db()
        self.assertEqual(report.status, ExpenseReport.Status.SYNC_FAILED)
        self.assertIn("Invalid category", report.last_sync_error)
        self.assertEqual(report.sync_attempts, 1)

    def test_draft_cannot_be_pushed(self):
        with self.assertRaises(ValueError):
            push_expense_report(self.make_report(), client=MockNetSuiteClient())

    @override_settings(NETSUITE={**__import__("django.conf").conf.settings.NETSUITE,
                                 "RECEIPT_RESTLET_SCRIPT_ID": "100", "RECEIPT_RESTLET_DEPLOY_ID": "1"})
    def test_receipts_uploaded_via_restlet(self):
        report = self.approved()
        line = report.lines.first()
        line.receipt = SimpleUploadedFile("r.pdf", b"%PDF-1.4 test")
        line.save()
        client = MockNetSuiteClient()
        push_expense_report(report, client=client)
        line.refresh_from_db()
        self.assertTrue(line.ns_receipt_file_id)
        self.assertEqual(client.files[0]["expenseReportId"], report.ns_internal_id)
        line.receipt.delete()


class ViewTests(BaseCase):
    def test_create_report_through_form(self):
        self.client.force_login(self.emp_user)
        data = {
            "tran_date": "2026-11-20", "purpose": "Conference",
            "lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "0", "lines-MIN_NUM_FORMS": "0", "lines-MAX_NUM_FORMS": "1000",
            "lines-0-expense_date": "2026-11-19", "lines-0-category": self.meals.pk, "lines-0-memo": "Lunch",
            "lines-0-currency": self.usd.pk, "lines-0-amount": "25.50", "lines-0-exchange_rate": "1",
            "submit": "1",
        }
        resp = self.client.post(reverse("expenses:report_create"), data)
        report = ExpenseReport.objects.get(purpose="Conference")
        self.assertRedirects(resp, reverse("expenses:report_detail", args=[report.pk]))
        self.assertEqual(report.status, ExpenseReport.Status.SUBMITTED)
        self.assertEqual(report.total, Decimal("25.50"))

    def test_other_users_cannot_see_report(self):
        report = self.make_report()
        self.client.force_login(self.other_user)
        self.assertEqual(self.client.get(reverse("expenses:report_detail", args=[report.pk])).status_code, 404)
        self.client.force_login(self.mgr_user)
        self.assertEqual(self.client.get(reverse("expenses:report_detail", args=[report.pk])).status_code, 200)

    def test_unlinked_user_gets_403_on_create(self):
        self.client.force_login(self.other_user)
        self.assertEqual(self.client.get(reverse("expenses:report_create")).status_code, 403)

    def test_pages_render(self):
        self.client.force_login(self.emp_user)
        for name in ["expenses:report_list", "expenses:report_create", "expenses:approval_list"]:
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
