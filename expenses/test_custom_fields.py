"""Custom fields: Setup, web form and sublist, API, policy, settlement copy and the NetSuite payload."""
from datetime import date
from decimal import Decimal

from django.urls import reverse
from rest_framework.test import APIClient

from netsuite.client import MockNetSuiteClient
from netsuite.sync import build_expense_report_payload
from tenants.context import tenant_context
from tenants.testing import grant

from . import custom_fields as cf
from . import services
from .models import CustomField, CustomFieldOption, ExpenseReport, ExpenseTransactionType
from .tests import BaseCase, User


class CustomFieldBase(BaseCase):
    def setUp(self):
        super().setUp()
        self.reimb = ExpenseTransactionType.objects.get(kind="reimbursement")
        self.cash = ExpenseTransactionType.objects.get(kind="cash_advance")
        self.cost = CustomField.objects.create(scope="header", key="cost_center", label="Cost center",
                                               field_type="ns_list", ns_field="custbody_cost_center",
                                               ns_list="customlist_cost_center", required=True)
        cf.refresh_options(self.cost, MockNetSuiteClient())
        self.project = CustomField.objects.create(scope="header", key="project", label="Project",
                                                  field_type="text", ns_field="custbody_project_code")
        self.attendees = CustomField.objects.create(scope="line", key="attendees", label="Attendees",
                                                    field_type="number", ns_field="custcol_attendees")
        self.attendees.transaction_types.add(self.reimb)
        self.billable = CustomField.objects.create(scope="line", key="billable", label="Billable",
                                                   field_type="list", ns_field="custcol_billable")
        CustomFieldOption.objects.create(field=self.billable, value="Y", label="Yes, bill the customer")
        CustomFieldOption.objects.create(field=self.billable, value="N", label="No")

    def login_employee(self):
        self.client.force_login(self.emp_user)
        self.client.post(reverse("expenses:select_employee"), {"employee": self.employee.pk})


class OptionsTests(CustomFieldBase):
    def test_options_from_netsuite_list(self):
        self.assertEqual(sorted(o.label for o in self.cost.options.filter(is_active=True)),
                         ["Head Office", "Sales East", "Sales West"])
        self.assertFalse(self.cost.options.get(value="4").is_active)    # inactive in NetSuite

    def test_nightly_refresh_includes_options(self):
        from netsuite.sync import pull_reference_data
        self.cost.options.all().delete()
        counts = pull_reference_data(client=MockNetSuiteClient())
        self.assertEqual(counts["custom field options"], 4)


class WebFormTests(CustomFieldBase):
    def form_data(self, **extra):
        data = {"transaction_type": self.reimb.pk, "tran_date": "2026-11-20", "purpose": "Customer visit",
                "lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "0", "lines-MIN_NUM_FORMS": "0",
                "lines-MAX_NUM_FORMS": "1000",
                "lines-0-expense_date": "2026-11-19", "lines-0-category": self.meals.pk, "lines-0-memo": "Dinner",
                "lines-0-currency": self.usd.pk, "lines-0-amount": "80", "lines-0-exchange_rate": "1"}
        data.update(extra)
        return data

    def test_form_shows_fields_and_saves_values(self):
        self.login_employee()
        page = self.client.get(reverse("expenses:report_create")).content.decode()
        for text in ("Cost center", "Head Office", "Project", "Attendees", "Billable"):
            self.assertIn(text, page)
        resp = self.client.post(reverse("expenses:report_create"), self.form_data(**{
            "cf_cost_center": "2", "cf_project": "PRJ-104", "lines-0-cf_attendees": "3",
            "lines-0-cf_billable": "Y"}))
        self.assertEqual(resp.status_code, 302, resp.content[:3000])
        report = ExpenseReport.objects.get()
        self.assertEqual(report.custom_values, {"cost_center": {"id": "2", "label": "Sales East"},
                                                "project": "PRJ-104"})
        self.assertEqual(report.lines.get().custom_values,
                         {"attendees": "3", "billable": {"id": "Y", "label": "Yes, bill the customer"}})
        detail = self.client.get(reverse("expenses:report_detail", args=[report.pk])).content.decode()
        self.assertIn("Sales East", detail)
        self.assertIn("Yes, bill the customer", detail)

    def test_required_and_validation(self):
        self.login_employee()
        resp = self.client.post(reverse("expenses:report_create"), self.form_data(**{
            "lines-0-cf_attendees": "many"}))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Cost center is required.")
        self.assertContains(resp, "Enter a number.")
        self.assertFalse(ExpenseReport.objects.exists())

    def test_type_specific_field_not_required_elsewhere(self):
        self.attendees.required = True
        self.attendees.save()
        self.login_employee()
        resp = self.client.post(reverse("expenses:report_create"), self.form_data(
            transaction_type=self.cash.pk, cf_cost_center="1", **{"lines-0-expense_date": "2026-11-29"}))
        self.assertEqual(resp.status_code, 302)       # Attendees only applies to Reimbursement


class PolicyAndPayloadTests(CustomFieldBase):
    def test_submit_requires_required_fields(self):
        from django.core.exceptions import ValidationError
        report = self.make_report(transaction_type=self.reimb, tran_date=date(2026, 11, 20))
        with self.assertRaisesMessage(ValidationError, "Cost center is required."):
            services.submit(report, self.emp_user)
        report.custom_values = {"cost_center": {"id": "1", "label": "Head Office"}}
        report.save()
        services.submit(report, self.emp_user)

    def test_payload_maps_to_netsuite_fields(self):
        report = self.make_report(transaction_type=self.reimb)
        report.custom_values = {"cost_center": {"id": "3", "label": "Sales West"}, "project": "PRJ-9",
                                "retired_field": "kept but not sent"}
        report.save()
        line = report.lines.first()
        line.custom_values = {"attendees": "4", "billable": {"id": "N", "label": "No"}}
        line.save()
        body = build_expense_report_payload(report)
        self.assertEqual(body["custbody_cost_center"], {"id": "3"})
        self.assertEqual(body["custbody_project_code"], "PRJ-9")
        item = body["expense"]["items"][0]
        self.assertEqual((item["custcol_attendees"], item["custcol_billable"]), (4.0, {"id": "N"}))
        self.assertNotIn("retired_field", str(body))

    def test_settlement_copies_values(self):
        advance = self.make_report(transaction_type=self.cash)
        advance.custom_values = {"project": "PRJ-1"}
        advance.status = "paid"
        advance.save()
        advance.lines.update(custom_values={"attendees": "2"})
        settlement = services.create_settlement(advance, self.emp_user)
        self.assertEqual(settlement.custom_values, {"project": "PRJ-1"})
        self.assertTrue(all(l.custom_values == {"attendees": "2"} for l in settlement.lines.all()))


class APITests(CustomFieldBase):
    def api(self):
        client = APIClient()
        client.force_authenticate(self.emp_user)
        return client

    def test_definitions_endpoint(self):
        data = self.api().get("/api/v1/custom-fields/").data
        by_key = {f["key"]: f for f in data}
        self.assertEqual(by_key["cost_center"]["type"], "ns_list")
        self.assertEqual(len(by_key["cost_center"]["options"]), 3)
        self.assertEqual(by_key["attendees"]["transaction_types"], [self.reimb.pk])

    def test_create_validate_and_patch(self):
        api = self.api()
        payload = {"employee": self.employee.pk, "tran_date": "2026-11-20", "purpose": "API",
                   "custom_fields": {"cost_center": "2", "project": "PRJ-7"},
                   "lines": [{"expense_date": "2026-11-19", "category": self.meals.pk, "currency": self.usd.pk,
                              "amount": "10", "custom_fields": {"attendees": 2, "billable": "Y"}}]}
        resp = api.post("/api/v1/reports/", payload, format="json")
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["custom_fields"]["cost_center"], {"id": "2", "label": "Sales East"})
        self.assertEqual(resp.data["lines"][0]["custom_fields"]["attendees"], "2")
        rid = resp.data["id"]
        bad = api.patch(f"/api/v1/reports/{rid}/", {"custom_fields": {"cost_center": "99", "nope": 1}},
                        format="json")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(set(bad.data["custom_fields"]), {"cost_center", "nope"})
        ok = api.patch(f"/api/v1/reports/{rid}/", {"custom_fields": {"project": None}}, format="json")
        self.assertEqual(ok.data["custom_fields"], {"cost_center": {"id": "2", "label": "Sales East"}})


class SetupTests(CustomFieldBase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser("root", "root@example.com", "pw")
        self.client.force_login(self.admin)
        from tenants.testing import switch
        switch(self.client, self.tenant)

    def post(self, pk=None, **data):
        url = reverse("expenses:setup_edit", args=["custom-fields", pk]) if pk else \
            reverse("expenses:setup_add", args=["custom-fields"])
        base = {"scope": "header", "label": "Trip ID", "field_type": "text", "order": "10", "is_active": "on",
                "options-TOTAL_FORMS": "0", "options-INITIAL_FORMS": "0", "options-MIN_NUM_FORMS": "0",
                "options-MAX_NUM_FORMS": "1000"}
        base.update(data)
        return self.client.post(url, base)

    def test_create_with_picker_and_key_from_label(self):
        page = self.client.get(reverse("expenses:setup_add", args=["custom-fields"])).content.decode()
        self.assertIn("custbody_trip_end", page)                       # suggested from NetSuite
        resp = self.post(ns_field="custbody_project_code")
        self.assertEqual(resp.status_code, 302, resp.content[:3000])
        self.assertEqual(CustomField.objects.get(label="Trip ID").key, "trip_id")

    def test_mapping_checks(self):
        self.assertContains(self.post(ns_field="custcol_attendees"), "goes to a custbody_")
        self.assertContains(self.post(field_type="checkbox", ns_field="custbody_project_code"),
                            "cannot take a checkbox value")
        self.assertContains(self.post(field_type="ns_list"), "Enter the NetSuite custom list")
        self.assertContains(self.post(field_type="list"), "Add at least one option")

    def test_typed_list_with_options(self):
        resp = self.post(label="Purpose code", field_type="list", **{
            "options-TOTAL_FORMS": "2", "options-0-value": "A", "options-0-label": "Audit",
            "options-0-order": "0", "options-0-is_active": "on",
            "options-1-value": "T", "options-1-label": "Training", "options-1-order": "1",
            "options-1-is_active": "on"})
        self.assertEqual(resp.status_code, 302, resp.content[:3000])
        self.assertEqual(list(CustomField.objects.get(key="purpose_code").options.values_list("label", flat=True)),
                         ["Audit", "Training"])

    def test_used_field_cannot_change_type_or_be_deleted(self):
        report = self.make_report()
        report.custom_values = {"project": "X"}
        report.save()
        form = self.client.get(reverse("expenses:setup_edit", args=["custom-fields", self.project.pk])).context["form"]
        self.assertTrue(form.fields["field_type"].disabled)
        resp = self.client.post(reverse("expenses:setup_delete", args=["custom-fields", self.project.pk]),
                                follow=True)
        self.assertContains(resp, "Deactivate it instead")

    def test_fields_belong_to_their_account(self):
        other = self.other_account()
        with tenant_context(other):
            self.assertFalse(CustomField.objects.exists())
            CustomField.objects.create(scope="header", key="cost_center", label="Their cost center")
        self.assertEqual(CustomField.objects.get(key="cost_center").label, "Cost center")
