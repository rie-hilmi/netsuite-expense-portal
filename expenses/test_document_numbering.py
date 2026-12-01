"""Document numbering: prefix/suffix with parameters, minimum digits, restarts, segment prefixes."""
from datetime import date

from django.urls import reverse
from rest_framework.test import APIClient

from netsuite.client import get_client
from netsuite.sync import build_expense_report_payload, pull_reference_data
from tenants.testing import switch

from . import numbering, services
from .forms import search_reports
from .models import (
    Department, DocumentNumbering, ExpenseReport, ExpenseTransactionType, Location, Subsidiary,
)
from .tests import BaseCase


def configure(document_type, **fields):
    """Put a document type's numbering in use (its row exists from the account's creation)."""
    row = DocumentNumbering.objects.get(document_type=document_type)
    for name, value in {"enabled": True, **fields}.items():
        setattr(row, name, value)
    row.save()
    return row


class TemplateTests(BaseCase):
    def test_invalid_parameter_message_lists_the_valid_ones(self):
        errors = numbering.template_errors("ER/{dddd}/{yy}")
        self.assertEqual(errors, ["{dddd} is invalid. Valid parameters are: {subsidiary}, {department}, {class}, "
                                  "{location}, {yyyy}, {yy}, {mm}, {dd}."])
        self.assertEqual(numbering.template_errors("ER/{subsidiary}-{yyyy}{mm}{dd}"), [])
        self.assertTrue(numbering.template_errors("ER/{yy"))              # unclosed brace
        self.assertTrue(numbering.template_errors("ER/}"))

    def test_restart_description(self):
        self.assertEqual(numbering.restart_description("ER-", ""), "Never")
        self.assertEqual(numbering.restart_description("{yy}-", ""), "Every year")
        self.assertEqual(numbering.restart_description("{yy}{mm}-", "/{location}"),
                         "Every month; separately per location")


class NumberingTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.config = configure("reimbursement", prefix="RB/{subsidiary}/{yy}/", min_digits=4)

    def test_number_given_on_first_save(self):
        report = self.make_report(tran_date=date(2026, 3, 5))
        self.assertEqual(report.document_number, "RB/PC/26/0001")        # PC = subsidiary prefix from NetSuite
        self.assertEqual(report.reference, "RB/PC/26/0001")
        self.assertEqual(self.make_report(tran_date=date(2026, 7, 1)).document_number, "RB/PC/26/0002")

    def test_year_parameter_restarts_every_year(self):
        self.make_report(tran_date=date(2026, 12, 31))
        self.assertEqual(self.make_report(tran_date=date(2027, 1, 1)).document_number, "RB/PC/27/0001")
        self.assertEqual(self.make_report(tran_date=date(2026, 6, 1)).document_number, "RB/PC/26/0002")

    def test_month_without_year_restarts_monthly_and_never_repeats(self):
        self.config.prefix, self.config.min_digits = "{mm}-", 2
        self.config.save()
        self.assertEqual(self.make_report(tran_date=date(2026, 3, 1)).document_number, "03-01")
        self.assertEqual(self.make_report(tran_date=date(2026, 4, 1)).document_number, "04-01")
        # March next year restarts at 1, but 03-01 is taken: the next free number is used
        self.assertEqual(self.make_report(tran_date=date(2027, 3, 1)).document_number, "03-02")

    def test_no_parameters_never_restart(self):
        self.config.prefix = "EXP-"
        self.config.save()
        self.make_report(tran_date=date(2026, 1, 1))
        self.assertEqual(self.make_report(tran_date=date(2030, 1, 1)).document_number, "EXP-0002")

    def test_separate_sequence_per_subsidiary_and_suffix(self):
        self.config.suffix = "/{department}"
        self.config.save()
        Department.objects.filter(pk=self.employee.department_id).update(doc_number_prefix="SLS")
        self.employee.refresh_from_db()
        self.assertEqual(self.make_report(tran_date=date(2026, 3, 1)).document_number, "RB/PC/26/0001/SLS")
        other = ExpenseReport.objects.create(employee=self.employee_id_sub, purpose="x", tran_date=date(2026, 3, 1))
        self.assertTrue(other.document_number.startswith("RB/ID/26/0001"))   # ID = the other subsidiary

    def test_type_without_setup_keeps_portal_reference(self):
        advance = ExpenseTransactionType.objects.filter(kind="cash_advance").first()
        report = self.make_report(transaction_type=advance)
        self.assertEqual(report.document_number, "")
        self.assertEqual(report.reference, f"ER-{report.pk:05d}")

    def test_draft_renumbered_when_type_changes_but_never_after_submit(self):
        configure("petty_cash", prefix="PC-", min_digits=3)
        report = self.make_report(tran_date=date(2026, 3, 1))
        self.assertEqual(report.document_number, "RB/PC/26/0001")
        report.transaction_type = ExpenseTransactionType.objects.get(kind="petty_cash")
        report.save()
        self.assertEqual(report.document_number, "PC-001")
        report.save()
        self.assertEqual(report.document_number, "PC-001")                  # stable while nothing changes
        services.submit(report, self.emp_user)
        report.refresh_from_db()
        report.status, report.transaction_type = "draft", ExpenseTransactionType.default()   # returned to draft
        report.save()
        self.assertEqual(report.document_number, "PC-001")                  # submitted once: kept

    def test_type_not_in_use_keeps_portal_reference(self):
        self.config.enabled = False
        self.config.save()
        report = self.make_report()
        self.assertEqual((report.document_number, report.reference), ("", f"ER-{report.pk:05d}"))

    def test_existing_reports_keep_their_numbers(self):
        self.config.enabled = False
        self.config.save()
        report = self.make_report()
        ExpenseReport.objects.filter(pk=report.pk).update(status="approved", submitted_at=report.created_at)
        configure("reimbursement", prefix="NEW-")
        report.refresh_from_db()
        report.save()
        self.assertEqual(report.document_number, "")

    def test_settlement_has_its_own_numbering(self):
        configure("cash_advance", prefix="CA-", min_digits=3)
        configure("settlement", prefix="ST-", min_digits=3)
        advance = self.make_report(transaction_type=ExpenseTransactionType.objects.get(kind="cash_advance"))
        self.assertEqual(advance.document_number, "CA-001")
        ExpenseReport.objects.filter(pk=advance.pk).update(status="paid")
        advance.refresh_from_db()
        settlement = services.create_settlement(advance, self.emp_user)
        self.assertEqual(settlement.document_number, "ST-001")

    def test_search_and_netsuite_payload(self):
        report = self.make_report(tran_date=date(2026, 3, 1))
        self.assertEqual(list(search_reports(ExpenseReport.objects.all(), number="PC/26/0001")), [report])
        self.assertNotIn("tranId", build_expense_report_payload(report))
        self.set_netsuite(send_document_number=True)
        self.assertEqual(build_expense_report_payload(report)["tranId"], "RB/PC/26/0001")

    def test_api_shows_document_number(self):
        report = self.make_report(tran_date=date(2026, 3, 1))
        api = APIClient()
        api.force_authenticate(self.emp_user)
        data = api.get(f"/api/v1/reports/{report.pk}/").json()
        self.assertEqual((data["document_number"], data["reference"]), ("RB/PC/26/0001", "RB/PC/26/0001"))


class SetupPageTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.mgr_user)
        self.make_admin(self.mgr_user)

    def make_admin(self, user):
        from tenants.models import Membership

        Membership.objects.filter(user=user).update(is_admin=True)
        switch(self.client, self.tenant, "admin")

    def test_one_row_per_type_no_add_or_delete(self):
        listing = self.client.get(reverse("expenses:setup_list", args=["document-numbering"]))
        self.assertEqual(DocumentNumbering.objects.count(), 4)              # created with the account
        self.assertNotContains(listing, "New document numbering")
        row = DocumentNumbering.objects.get(document_type="reimbursement")
        self.assertFalse(row.enabled)
        self.assertEqual(self.client.get(reverse("expenses:setup_add", args=["document-numbering"])).status_code, 403)
        self.assertEqual(self.client.post(reverse("expenses:setup_delete", args=["document-numbering", row.pk]))
                         .status_code, 403)
        page = self.client.get(reverse("expenses:setup_edit", args=["document-numbering", row.pk]))
        self.assertNotContains(page, "Delete document numbering")

    def test_admin_configures_numbering(self):
        row = DocumentNumbering.objects.get(document_type="reimbursement")
        url = reverse("expenses:setup_edit", args=["document-numbering", row.pk])
        self.assertContains(self.client.get(url), "data-numbering-template")
        resp = self.client.post(url, {"enabled": "on", "prefix": "ER/{dddd}/", "suffix": "", "min_digits": "5",
                                      "document_type": "settlement"})
        self.assertContains(resp, "{dddd} is invalid. Valid parameters are: {subsidiary}")
        resp = self.client.post(url, {"enabled": "on", "prefix": "ER/{subsidiary}/{yy}/", "suffix": "",
                                      "min_digits": "5", "document_type": "settlement"})
        self.assertEqual(resp.status_code, 302)
        row.refresh_from_db()
        self.assertEqual((row.document_type, row.enabled, row.prefix), ("reimbursement", True, "ER/{subsidiary}/{yy}/"))
        listing = self.client.get(reverse("expenses:setup_list", args=["document-numbering"]))
        self.assertContains(listing, "Every year; separately per subsidiary")

    def test_prefix_from_netsuite_can_be_overridden(self):
        sub = Subsidiary.objects.get(ns_id="1")
        self.assertEqual((sub.doc_number_prefix, sub.ns_doc_number_prefix), ("PC", "PC"))
        url = reverse("expenses:setup_edit", args=["subsidiaries", sub.pk])
        self.assertContains(self.client.get(url), "Transaction Prefix: “PC”")
        self.assertEqual(self.client.post(url, {"doc_number_prefix": "PARENT"}).status_code, 302)
        sub.refresh_from_db()
        self.assertEqual((sub.doc_number_prefix, sub.doc_number_prefix_overridden), ("PARENT", True))
        pull_reference_data(get_client())                          # NetSuite does not overwrite it
        sub.refresh_from_db()
        self.assertEqual(sub.doc_number_prefix, "PARENT")
        self.client.post(url, {"doc_number_prefix": "PC"})          # back to NetSuite's value
        sub.refresh_from_db()
        self.assertFalse(sub.doc_number_prefix_overridden)
        self.assertEqual(Location.objects.get(ns_id="2").doc_number_prefix, "JKT")

    def test_department_prefix_is_set_in_the_portal(self):
        dept = Department.objects.get(ns_id="1")
        url = reverse("expenses:setup_edit", args=["departments", dept.pk])
        self.assertContains(self.client.post(url, {"doc_number_prefix": "S{"}), "cannot contain curly braces")
        self.client.post(url, {"doc_number_prefix": "SLS"})
        dept.refresh_from_db()
        self.assertEqual(dept.doc_number_prefix, "SLS")
        self.assertEqual(dept.name, "Sales")                       # NetSuite fields are not changed
