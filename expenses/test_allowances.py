"""Mileage and per diem: amount = quantity × rate, no receipt, no category limit; web, API, NetSuite."""
from decimal import Decimal

from django.urls import reverse
from rest_framework.test import APIClient

from netsuite.sync import build_expense_report_payload

from . import policy
from .models import AllowanceRate, CategoryLimit, ExpenseCategory, ExpenseLine
from .tests import BaseCase, User


class AllowanceBase(BaseCase):
    def setUp(self):
        super().setUp()
        self.mileage = ExpenseCategory.objects.get(name="Mileage")
        self.car = AllowanceRate.objects.create(kind="mileage", name="Car", currency=self.usd, rate=Decimal("0.58"),
                                                category=self.mileage)
        self.per_diem = AllowanceRate.objects.create(kind="per_diem", name="Domestic", currency=self.usd,
                                                     rate=Decimal("45"), category=self.meals)


class LineTests(AllowanceBase):
    def test_amount_category_and_currency_come_from_the_rate(self):
        report = self.make_report()
        line = report.lines.create(allowance_rate=self.car, quantity=Decimal("120"), category=self.meals,
                                   currency=self.eur, amount=Decimal("1"))
        line.refresh_from_db()
        self.assertEqual((line.amount, line.category, line.currency), (Decimal("69.60"), self.mileage, self.usd))
        line.allowance_rate = None
        line.save()
        self.assertIsNone(ExpenseLine.objects.get(pk=line.pk).quantity)

    def test_no_receipt_needed_and_no_category_limit(self):
        CategoryLimit.objects.create(category=self.meals, currency=self.usd, max_amount=Decimal("50"), blocking=True)
        report = self.make_report()
        report.lines.all().delete()
        report.lines.create(allowance_rate=self.per_diem, quantity=Decimal("3"), category=self.meals,
                            currency=self.usd, amount=Decimal("1"))     # 135.00, over the 50 Meals limit
        result = policy.check(report)
        self.assertEqual(result.errors, [])

    def test_netsuite_gets_quantity_and_rate(self):
        report = self.make_report()
        report.lines.all().delete()
        report.lines.create(allowance_rate=self.car, quantity=Decimal("100"), category=self.mileage,
                            currency=self.usd, amount=Decimal("1"))
        item = build_expense_report_payload(report)["expense"]["items"][0]
        self.assertEqual((item["quantity"], item["rate"], item["foreignAmount"]), (100.0, 0.58, 58.0))


class FormAndApiTests(AllowanceBase):
    def form_data(self, **line):
        data = {"tran_date": "2026-11-20", "purpose": "Site visit", "lines-TOTAL_FORMS": "1",
                "lines-INITIAL_FORMS": "0", "lines-MIN_NUM_FORMS": "0", "lines-MAX_NUM_FORMS": "1000",
                "lines-0-expense_date": "2026-11-19", "lines-0-exchange_rate": "1"}
        data.update({f"lines-0-{k}": v for k, v in line.items()})
        return data

    def test_web_form(self):
        self.client.force_login(self.emp_user)
        self.client.post(reverse("expenses:select_employee"), {"employee": self.employee.pk})
        resp = self.client.post(reverse("expenses:report_create"), self.form_data(allowance_rate=self.car.pk))
        self.assertContains(resp, "Enter the kilometres.")
        resp = self.client.post(reverse("expenses:report_create"),
                                self.form_data(allowance_rate=self.car.pk, quantity="50"))
        self.assertEqual(resp.status_code, 302, resp.content[:3000])
        line = ExpenseLine.objects.get()
        self.assertEqual((line.amount, line.category, line.quantity), (Decimal("29.00"), self.mileage, Decimal("50")))
        page = self.client.get(reverse("expenses:report_detail", args=[line.report_id]))
        self.assertContains(page, "Car: 50 km × 0.58")

    def test_api(self):
        api = APIClient()
        api.force_authenticate(self.emp_user)
        rates = api.get("/api/v1/allowance-rates/").json()
        self.assertEqual({r["name"] for r in rates}, {"Car", "Domestic"})
        resp = api.post("/api/v1/reports/", {"employee": self.employee.pk, "tran_date": "2026-11-20",
                                             "purpose": "Trip", "lines": [
                                                 {"expense_date": "2026-11-19", "allowance_rate": self.per_diem.pk,
                                                  "quantity": "2"}]}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        line = resp.json()["lines"][0]
        self.assertEqual((line["amount"], line["quantity"], line["category"]), ("90.00", "2.00", self.meals.pk))
        resp = api.post("/api/v1/reports/", {"employee": self.employee.pk, "tran_date": "2026-11-20",
                                             "purpose": "Trip", "lines": [{"expense_date": "2026-11-19"}]},
                        format="json")
        self.assertEqual(resp.status_code, 400)

    def test_setup_page(self):
        self.client.force_login(User.objects.create_superuser("root", "root@example.com", "pw"))
        url = reverse("expenses:setup_add", args=["mileage-per-diem"])
        resp = self.client.post(url, {"kind": "mileage", "name": "car", "currency": self.usd.pk, "rate": "0.6",
                                      "category": self.mileage.pk, "is_active": "on"})
        self.assertContains(resp, "There is already a rate with this name.")
        self.client.post(url, {"kind": "mileage", "name": "Van", "currency": self.usd.pk, "rate": "0.7",
                               "category": self.mileage.pk, "is_active": "on"})
        listing = self.client.get(reverse("expenses:setup_list", args=["mileage-per-diem"]))
        self.assertContains(listing, "0.7 USD per km")
