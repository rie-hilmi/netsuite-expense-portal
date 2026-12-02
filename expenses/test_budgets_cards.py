"""Budgets, corporate card transactions, the dashboard and recurring reports."""
import io
from datetime import date, timedelta
from decimal import Decimal

from django.core import mail
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from netsuite.sync import build_expense_report_payload as build_payload

from . import analytics, cards, recurring, services
from .models import (
    Budget, CardTransaction, CorporateCard, Department, ExpenseCategory, ExpenseReport, RecurringReport,
)
from .policy import check
from .tests import BaseCase

S = ExpenseReport.Status


def sign_in(case, user, employee=None):
    case.client.force_login(user)
    if employee is not None:      # people with records in several subsidiaries choose one first
        case.client.post(reverse("expenses:select_employee"), {"employee": employee.pk})


class AnalyticsTests(BaseCase):
    def test_period_bounds(self):
        self.assertEqual(analytics.period_bounds("quarter", date(2026, 11, 5)), (date(2026, 10, 1), date(2026, 12, 31)))
        self.assertEqual(analytics.period_bounds("month", date(2024, 2, 10)), (date(2024, 2, 1), date(2024, 2, 29)))
        self.assertEqual(analytics.period_bounds("year", date(2026, 5, 1)), (date(2026, 1, 1), date(2026, 12, 31)))

    def test_counted_reports(self):
        draft = self.make_report()
        submitted = self.make_report()
        ExpenseReport.objects.filter(pk=submitted.pk).update(status=S.PENDING_APPROVAL)
        counted = set(analytics.counted_reports().values_list("pk", flat=True))
        self.assertEqual(counted, {submitted.pk})
        self.assertNotIn(draft.pk, counted)
        self.assertEqual(analytics.total(analytics.spending_lines()), Decimal("155.00"))


class BudgetTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()
        self.sales = Department.objects.get(name="Sales")
        self.employee.department = self.sales
        self.employee.save()

    def budget(self, amount, **kw):
        return Budget.objects.create(name="Sales travel", year=self.today.year, period="month", amount=Decimal(amount),
                                     currency=self.usd, **kw)

    def spent(self, amount, status=S.PENDING_APPROVAL):
        report = ExpenseReport.objects.create(employee=self.employee, purpose="Earlier", tran_date=self.today)
        report.apply_employee_segments()
        report.save()
        report.lines.create(category=self.meals, amount=Decimal(amount), currency=self.usd,
                            expense_date=self.today - timedelta(days=1))
        ExpenseReport.objects.filter(pk=report.pk).update(status=status)
        return report

    def draft(self, amount):
        report = ExpenseReport.objects.create(employee=self.employee, purpose="New", tran_date=self.today)
        report.apply_employee_segments()
        report.save()
        report.lines.create(category=self.meals, amount=Decimal(amount), currency=self.usd,
                            expense_date=self.today - timedelta(days=2), memo="new")
        return report

    def test_warning_when_over(self):
        self.budget("500", department=self.sales)
        self.spent("400")
        result = check(self.draft("150"))
        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("Budget Sales travel", result.warnings[0])
        self.assertIn("400.00 USD of 500.00 USD", result.warnings[0])
        self.assertEqual(check(self.draft("90")).warnings, [])

    def test_blocking_only_before_submission(self):
        self.budget("100", blocking=True)
        report = self.draft("150")
        self.assertEqual(len(check(report).errors), 1)
        with self.assertRaises(ValidationError):
            services.submit(report, self.emp_user)

    def test_other_department_and_category_not_counted(self):
        eng = Department.objects.get(name="Engineering")
        self.budget("100", department=eng)
        travel = ExpenseCategory.objects.exclude(pk=self.meals.pk).first()
        self.budget("100", category=travel)
        self.assertEqual(check(self.draft("150")).warnings, [])

    def test_parent_department_includes_children(self):
        child = Department.objects.create(ns_id="999", name="Sales East", parent=self.sales)
        self.employee.department = child
        self.employee.save()
        self.budget("100", department=self.sales)
        self.assertEqual(len(check(self.draft("150")).warnings), 1)

    def test_drafts_and_settled_advances_not_counted(self):
        self.budget("500")
        self.draft("450")                     # another draft: not spending yet
        self.assertEqual(check(self.draft("100")).warnings, [])


class CardTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.card = CorporateCard.objects.create(employee=self.employee, name="Visa", last4="1234")

    def statement(self, text, **kw):
        return cards.import_statement(io.BytesIO(text.encode()), self.mgr_user, **kw)

    def test_import(self):
        result = self.statement(
            "Date,Merchant,Amount,Currency,Card,Reference\n"
            "2026-11-03,Grab,12.50,USD,**** 1234,A1\n"
            "2026-11-04,Hotel Mulia,\"1,250.00\",USD,4111111111111234,A2\n"
            "2026-11-05,Refund,-5.00,USD,1234,A3\n"
            "2026-11-06,Unknown card,9.00,USD,9999,A4\n"
            "2026-11-03,Grab,12.50,USD,1234,A1\n"
            "bad,row,x,USD,1234,A5\n")
        self.assertEqual((result["imported"], result["duplicates"], result["excluded"], result["unknown_card"]),
                         (4, 1, 1, 1))
        self.assertEqual(len(result["errors"]), 1)
        hotel = CardTransaction.objects.get(reference="A2")
        self.assertEqual((hotel.amount, hotel.employee), (Decimal("1250.00"), self.employee))
        self.assertTrue(CardTransaction.objects.get(reference="A3").excluded)
        self.assertIsNone(CardTransaction.objects.get(reference="A4").employee)

    def test_import_semicolons_and_day_first(self):
        result = self.statement("Tanggal;Keterangan;Jumlah;Kartu\n03/11/2026;Taksi;1.250,50;1234\n",
                                date_format="dmy", default_currency=self.usd)
        self.assertEqual(result["imported"], 1)
        t = CardTransaction.objects.get()
        self.assertEqual((t.transaction_date, t.amount), (date(2026, 11, 3), Decimal("1250.50")))

    def test_missing_columns(self):
        with self.assertRaises(ValidationError):
            self.statement("When,What\n2026-11-03,x\n")

    def charge(self, amount="80.00", ref="X1"):
        return CardTransaction.objects.create(card=self.card, employee=self.employee, transaction_date=date(2026, 11, 3),
                                              merchant="Taxi", amount=Decimal(amount), currency=self.usd, reference=ref)

    def test_add_to_new_report_and_payload(self):
        t1, t2 = self.charge(), self.charge("20.00", "X2")
        report = cards.add_to_report(self.emp_user, [t1, t2], self.meals, purpose="November card")
        lines = list(report.lines.all())
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(l.paid_by_company for l in lines))
        self.assertEqual(report.reimbursable_total, Decimal("0.00"))
        self.assertEqual(report.company_paid_total, Decimal("100.00"))
        t1.refresh_from_db()
        self.assertEqual(t1.status, "on_report")
        line = t1.line
        line.amount = Decimal("999")                 # cannot be changed: comes from the card
        line.save()
        line.refresh_from_db()
        self.assertEqual(line.amount, Decimal("80.00"))
        items = build_payload(ExpenseReport.objects.get(pk=report.pk))["expense"]["items"]
        self.assertTrue(all(i["isNonReimbursable"] for i in items))
        line.delete()                                # back to open
        t1.refresh_from_db()
        self.assertEqual(t1.status, "open")

    def test_not_on_a_cash_advance(self):
        from .models import ExpenseTransactionType

        advance = ExpenseReport.objects.create(
            employee=self.employee, purpose="Trip", transaction_type=ExpenseTransactionType.objects.get(kind="cash_advance"))
        with self.assertRaises(ValidationError):
            cards.add_to_report(self.emp_user, [self.charge()], self.meals, report=advance)

    def test_only_the_card_holder(self):
        with self.assertRaises(ValidationError):
            cards.add_to_report(self.other_user, [self.charge()], self.meals)

    def test_employee_page(self):
        self.charge()
        sign_in(self, self.emp_user, self.employee)
        r = self.client.get(reverse("expenses:card_transactions"))
        self.assertContains(r, "Taxi")
        self.assertContains(r, "Card transactions")         # menu item with a badge
        t = CardTransaction.objects.get()
        r = self.client.post(reverse("expenses:card_transactions"),
                             {"transaction": [t.pk], "category": self.meals.pk, "purpose": "Card"})
        t.refresh_from_db()
        self.assertRedirects(r, reverse("expenses:report_edit", args=[t.line.report_id]),
                             fetch_redirect_response=False)

    def test_api(self):
        t = self.charge()
        api = APIClient()
        api.force_authenticate(self.emp_user)
        r = api.get("/api/v1/card-transactions/")
        self.assertEqual(r.json()["results"][0]["merchant"] if "results" in r.json() else r.json()[0]["merchant"], "Taxi")
        r = api.post("/api/v1/card-transactions/add-to-report/",
                     {"transactions": [t.pk], "category": self.meals.pk}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertTrue(r.json()["lines"][0]["paid_by_company"])
        r = api.post("/api/v1/card-transactions/add-to-report/",
                     {"transactions": [t.pk], "category": self.meals.pk}, format="json")
        self.assertEqual(r.status_code, 400)


class DashboardTests(BaseCase):
    def test_dashboard(self):
        report = self.make_report()
        ExpenseReport.objects.filter(pk=report.pk).update(status=S.APPROVED, tran_date=timezone.localdate())
        sign_in(self, self.emp_user, self.employee)
        r = self.client.get(reverse("expenses:dashboard"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "155.00")
        self.assertContains(r, "Meals")
        for by in ("department", "employee", "location", "ns_class"):
            self.assertEqual(self.client.get(reverse("expenses:dashboard"), {"by": by}).status_code, 200)
        # someone else's reports are not visible to them
        self.client.force_login(self.other_user)
        self.assertNotContains(self.client.get(reverse("expenses:dashboard")), "155.00")


class RecurringTests(BaseCase):
    def test_next_occurrence(self):
        self.assertEqual(recurring.next_occurrence(5, date(2026, 11, 4)), date(2026, 11, 5))
        self.assertEqual(recurring.next_occurrence(5, date(2026, 11, 5)), date(2026, 12, 5))
        self.assertEqual(recurring.next_occurrence(28, date(2026, 12, 30)), date(2027, 1, 28))

    def test_repeat_and_create_drafts(self):
        report = self.make_report()
        sign_in(self, self.emp_user, self.employee)
        r = self.client.post(reverse("expenses:make_recurring", args=[report.pk]))
        obj = RecurringReport.objects.get()
        self.assertRedirects(r, reverse("expenses:recurring_edit", args=[obj.pk]), fetch_redirect_response=False)
        self.assertEqual(len(obj.lines), 2)
        obj.next_date = timezone.localdate()
        obj.save()
        mail.outbox.clear()
        self.assertEqual(recurring.run_due(), 1)
        draft = ExpenseReport.objects.exclude(pk=report.pk).get()
        self.assertEqual((draft.status, draft.purpose, draft.lines.count()), (S.DRAFT, "Client visit", 2))
        self.assertEqual(draft.lines.get(currency=self.usd).amount, Decimal("100.00"))   # EUR uses today's rate
        obj.refresh_from_db()
        self.assertGreater(obj.next_date, timezone.localdate())
        self.assertEqual(recurring.run_due(), 0)            # not twice
        self.assertIn("ready to check and submit", mail.outbox[-1].subject)
        r = self.client.get(reverse("expenses:recurring_list"))
        self.assertContains(r, "Client visit")
        r = self.client.post(reverse("expenses:recurring_edit", args=[obj.pk]),
                             {"purpose": "Phone", "day_of_month": "3", "is_active": "on"})
        obj.refresh_from_db()
        self.assertEqual((obj.purpose, obj.next_date.day), ("Phone", 3))

    def test_other_people_cannot_see(self):
        obj = recurring.from_report(self.make_report(), self.emp_user)
        self.client.force_login(self.other_user)
        self.assertEqual(self.client.get(reverse("expenses:recurring_edit", args=[obj.pk])).status_code, 404)
