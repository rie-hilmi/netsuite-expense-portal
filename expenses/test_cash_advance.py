"""Transaction types, Cash Advance and Cash Advance Settlement."""
import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from netsuite import client as ns_client
from netsuite.client import MockNetSuiteClient
from netsuite.sync import build_expense_report_payload, pull_reference_data, push_expense_report

from . import services
from .models import Currency, Employee, ExpenseCategory, ExpenseReport, ExpenseTransactionType
from .policy import check

User = get_user_model()
FIELDS = {"type": "custbody_exp_txn_type", "is_settlement": "custbody_exp_is_settlement",
          "ca": "custbody_exp_ca_ref", "settlement": "custbody_exp_settlement_ref",
          "advance": "custbody_exp_advance_amount", "due": "custbody_exp_amount_due",
          "return_date": "custbody_exp_return_date"}


@override_settings(EXPENSE_MAX_AGE_DAYS=0)
class CashAdvanceBase(TestCase):
    def setUp(self):
        ns_client._mock_singleton = None
        self.mgr = User.objects.create_user("alex", "manager@example.com", "pw")
        self.emp = User.objects.create_user("sam", "employee@example.com", "pw")
        self.client_ns = MockNetSuiteClient()
        pull_reference_data(client=self.client_ns)
        self.sam = Employee.objects.get(user=self.emp, subsidiary__ns_id="1")
        self.usd, self.eur = Currency.objects.get(symbol="USD"), Currency.objects.get(symbol="EUR")
        self.meals = ExpenseCategory.objects.get(name="Meals")
        self.hotel = ExpenseCategory.objects.get(name="Lodging")       # requires a receipt
        self.ca_type = ExpenseTransactionType.objects.get(kind="cash_advance")

    def paid_advance(self, lines=((Decimal("300"), "hotel"), (Decimal("100"), "meals"))):
        """A Cash Advance for a trip next week, approved, posted and paid."""
        trip = timezone.localdate() + datetime.timedelta(days=7)
        ca = ExpenseReport.objects.create(employee=self.sam, purpose="Trip to Surabaya", transaction_type=self.ca_type)
        ca.apply_employee_segments()
        ca.save()
        for amount, cat in lines:
            ca.lines.create(category=self.hotel if cat == "hotel" else self.meals, amount=amount,
                            currency=self.usd, expense_date=trip, memo=cat)
        services.submit(ca, self.emp)                       # future dates + no receipts are fine on an advance
        services.approve(ca, self.mgr)                      # posted to (mock) NetSuite
        ca.refresh_from_db()
        services.apply_netsuite_status(ca, "paid", paid_date=timezone.localdate(), payment_reference="ADV-1")
        ca.refresh_from_db()
        return ca

    def web(self, user):
        c = Client()
        c.force_login(user)
        if user == self.emp:
            c.post("/subsidiary/", {"employee": self.sam.pk})
        return c

    def settle(self, ca, amounts, receipts=True, **header):
        """Fill in the settlement through the web form like the employee would."""
        settlement = ExpenseReport.objects.get(settles=ca)
        lines = list(settlement.lines.order_by("expense_date", "id"))
        data = {"tran_date": timezone.localdate().isoformat(), "purpose": settlement.purpose,
                "lines-TOTAL_FORMS": len(lines), "lines-INITIAL_FORMS": len(lines),
                "lines-MIN_NUM_FORMS": 0, "lines-MAX_NUM_FORMS": 1000, **header}
        for i, (line, amount) in enumerate(zip(lines, amounts)):
            data[f"lines-{i}-id"] = line.pk
            data[f"lines-{i}-amount"] = str(amount)
            if receipts and amount:
                data[f"lines-{i}-receipt"] = SimpleUploadedFile(f"r{i}.pdf", b"%PDF-1.4")
        return self.web(self.emp).post(f"/reports/{settlement.pk}/edit/", data)


class TransactionTypeTests(CashAdvanceBase):
    def test_types_pulled_from_netsuite_with_kind(self):
        self.assertEqual(dict(ExpenseTransactionType.objects.values_list("name", "kind")),
                         {"Reimbursement": "reimbursement", "Petty Cash": "petty_cash", "Cash Advance": "cash_advance"})
        self.assertEqual(ExpenseTransactionType.default().name, "Reimbursement")

    def test_default_is_reimbursement_and_type_goes_to_netsuite(self):
        c = self.web(self.emp)
        page = c.get("/reports/new/")
        self.assertContains(page, "Transaction type")
        self.assertContains(page, "Petty Cash")
        data = {"tran_date": "2026-11-20", "purpose": "Taxi", "lines-TOTAL_FORMS": 1, "lines-INITIAL_FORMS": 0,
                "lines-MIN_NUM_FORMS": 0, "lines-MAX_NUM_FORMS": 1000, "lines-0-expense_date": "2026-11-19",
                "lines-0-category": self.meals.pk, "lines-0-currency": self.usd.pk, "lines-0-amount": "12",
                "lines-0-exchange_rate": "1"}
        c.post("/reports/new/", data)
        report = ExpenseReport.objects.get(purpose="Taxi")
        self.assertEqual((report.kind, report.type_label), ("reimbursement", "Reimbursement"))
        petty = ExpenseTransactionType.objects.get(kind="petty_cash")
        c.post("/reports/new/", {**data, "purpose": "Office supplies", "transaction_type": petty.pk})
        report = ExpenseReport.objects.get(purpose="Office supplies")
        self.assertEqual(report.kind, "petty_cash")
        self.assertEqual(build_expense_report_payload(report)[FIELDS["type"]], {"id": petty.ns_id})
        self.assertIs(build_expense_report_payload(report)[FIELDS["is_settlement"]], False)

    def test_zero_amount_only_on_settlements(self):
        data = {"tran_date": "2026-11-20", "purpose": "Zero", "lines-TOTAL_FORMS": 1, "lines-INITIAL_FORMS": 0,
                "lines-MIN_NUM_FORMS": 0, "lines-MAX_NUM_FORMS": 1000, "lines-0-expense_date": "2026-11-19",
                "lines-0-category": self.meals.pk, "lines-0-currency": self.usd.pk, "lines-0-amount": "0",
                "lines-0-exchange_rate": "1"}
        resp = self.web(self.emp).post("/reports/new/", data)
        self.assertContains(resp, "greater than zero")


class CashAdvanceTests(CashAdvanceBase):
    def test_advance_allows_planned_future_dates_and_no_receipts(self):
        ca = self.paid_advance()
        self.assertEqual(ca.status, "paid")
        self.assertTrue(ca.is_cash_advance)

    def test_create_settlement_only_when_paid_and_by_the_author(self):
        ca = ExpenseReport.objects.create(employee=self.sam, purpose="Trip", transaction_type=self.ca_type)
        ca.lines.create(category=self.meals, amount=Decimal("10"), currency=self.usd)
        self.assertFalse(services.can_create_settlement(self.emp, ca))
        with self.assertRaisesMessage(ValidationError, "once it has been paid"):
            services.create_settlement(ca, self.emp)
        ca = self.paid_advance()
        self.assertEqual(ca.settlement_state, "not_settled")
        self.assertTrue(services.can_create_settlement(self.emp, ca))
        self.assertFalse(services.can_create_settlement(self.mgr, ca))
        with self.assertRaises(PermissionDenied):
            services.create_settlement(ca, self.mgr)
        page = self.web(self.emp).get(f"/reports/{ca.pk}/")
        self.assertContains(page, "Create Settlement")
        self.assertNotContains(self.web(self.mgr).get(f"/reports/{ca.pk}/"), "Create Settlement")

    def test_settlement_is_a_prefilled_copy_and_links_both_ways(self):
        ca = self.paid_advance()
        resp = self.web(self.emp).post(f"/reports/{ca.pk}/create-settlement/")
        settlement = ExpenseReport.objects.get(settles=ca)
        self.assertRedirects(resp, f"/reports/{settlement.pk}/edit/", fetch_redirect_response=False)
        self.assertEqual((settlement.is_settlement, settlement.kind, settlement.status), (True, "cash_advance", "draft"))
        ca.refresh_from_db()
        self.assertEqual(ca.settlement, settlement)
        self.assertEqual(ca.settlement_state, "in_progress")
        pairs = [(l.advance_line_id, l.amount, l.category_id, l.expense_date) for l in settlement.lines.all()]
        self.assertEqual(sorted(pairs), sorted((l.pk, l.amount, l.category_id, l.expense_date) for l in ca.lines.all()))
        # second click: the same settlement
        self.assertEqual(services.create_settlement(ca, self.emp), settlement)
        self.assertEqual(ExpenseReport.objects.filter(settles=ca).count(), 1)
        page = self.web(self.emp).get(f"/reports/{settlement.pk}/edit/")
        self.assertContains(page, "Advance (")
        self.assertNotContains(page, 'id="add-line"')                        # no adding lines
        self.assertContains(page, "Cash Advance Settlement")

    def test_only_actual_amounts_change_and_lines_are_fixed(self):
        ca = self.paid_advance()
        services.create_settlement(ca, self.emp)
        settlement = ExpenseReport.objects.get(settles=ca)
        first = settlement.lines.order_by("expense_date", "id").first()
        before = {(l.pk, l.category_id, l.expense_date, l.memo) for l in settlement.lines.all()}
        self.settle(ca, [Decimal("250"), Decimal("0")], **{
            "lines-0-category": self.meals.pk, "lines-0-memo": "changed",            # ignored
            "lines-TOTAL_FORMS": 3, "lines-2-amount": "999", "lines-2-category": self.meals.pk})  # extra form ignored
        self.assertEqual(settlement.lines.count(), 2)
        self.assertEqual({(l.pk, l.category_id, l.expense_date, l.memo) for l in settlement.lines.all()}, before)
        first.refresh_from_db()
        self.assertEqual(first.amount, Decimal("250"))
        # negative actual amounts are refused
        resp = self.settle(ca, [Decimal("-5"), Decimal("0")])
        self.assertContains(resp, "cannot be negative")
        # a line removed behind the portal's back blocks submission
        settlement.lines.filter(amount=0).delete()
        with self.assertRaisesMessage(ValidationError, "exactly the lines of its Cash Advance"):
            services.submit(settlement, self.emp)

    def test_actual_higher_company_pays_the_difference(self):
        ca = self.paid_advance()                                           # 400 advance
        services.create_settlement(ca, self.emp)
        self.settle(ca, [Decimal("320"), Decimal("130")], submit="1")      # 450 actual
        settlement = ExpenseReport.objects.get(settles=ca)
        self.assertEqual(settlement.status, "pending_approval")
        self.assertEqual((settlement.total, settlement.advance_total, settlement.amount_due),
                         (Decimal("450.00"), Decimal("400.00"), Decimal("50.00")))
        services.approve(settlement, self.mgr)
        settlement.refresh_from_db()
        ca.refresh_from_db()
        self.assertEqual(ca.settlement_state, "settled")
        sent = self.sent_payload(settlement)
        self.assertEqual((sent[FIELDS["is_settlement"]], sent[FIELDS["ca"]], sent[FIELDS["advance"]], sent[FIELDS["due"]]),
                         (True, {"id": ca.ns_internal_id}, 400.0, 50.0))
        self.assertEqual(sent[FIELDS["type"]], {"id": self.ca_type.ns_id})
        # the Cash Advance in NetSuite now points to its settlement
        ca_record = next(r for r in ns_client.get_client().records.values() if r["id"] == ca.ns_internal_id)
        self.assertEqual(ca_record[FIELDS["settlement"]], {"id": settlement.ns_internal_id})
        page = self.web(self.emp).get(f"/reports/{settlement.pk}/")
        self.assertContains(page, "To be paid to the employee")

    def sent_payload(self, report):
        records = ns_client.get_client().records
        return next(r for r in records.values() if r["id"] == report.ns_internal_id)

    @override_settings(NETSUITE={**__import__("django.conf").conf.settings.NETSUITE,
                                 "RECEIPT_RESTLET_SCRIPT_ID": "10", "RECEIPT_RESTLET_DEPLOY_ID": "1"})
    def test_actual_lower_employee_returns_the_difference(self):
        ca = self.paid_advance()                                           # 400 advance
        services.create_settlement(ca, self.emp)
        self.settle(ca, [Decimal("280"), Decimal("0")])                     # 280 actual, nothing on meals
        settlement = ExpenseReport.objects.get(settles=ca)
        self.assertEqual((settlement.amount_due, settlement.amount_to_return), (Decimal("-120.00"), Decimal("120.00")))
        warnings = check(settlement).warnings
        self.assertTrue(any("120.00 USD of the advance is to be returned" in w and "payment date" in w
                            for w in warnings), warnings)
        self.assertFalse(any("duplicate" in w for w in warnings), warnings)   # copied from its own advance
        self.settle(ca, [Decimal("280"), Decimal("0")], submit="1", return_payment_date="2026-11-25",
                    return_proof=SimpleUploadedFile("transfer.pdf", b"%PDF-1.4 transfer"))
        settlement.refresh_from_db()
        self.assertEqual(str(settlement.return_payment_date), "2026-11-25")
        self.assertFalse(any("to be returned" in w for w in check(settlement).warnings))
        services.approve(settlement, self.mgr)
        settlement.refresh_from_db()
        sent = self.sent_payload(settlement)
        self.assertEqual((sent[FIELDS["due"]], sent[FIELDS["return_date"]]), (-120.0, "2026-11-25"))
        self.assertEqual(len(sent["expense"]["items"]), 1)               # the zero line is not posted
        self.assertTrue(settlement.ns_return_proof_file_id)              # proof attached in NetSuite
        page = self.web(self.emp).get(f"/reports/{settlement.pk}/")
        self.assertContains(page, "To be returned to the company")
        self.assertContains(page, "Nothing to pay to the employee")
        settlement.return_proof.delete()

    def test_nothing_spent_nothing_posted(self):
        ca = self.paid_advance()
        services.create_settlement(ca, self.emp)
        self.settle(ca, [Decimal("0"), Decimal("0")], submit="1")
        settlement = ExpenseReport.objects.get(settles=ca)
        calls_before = len(ns_client.get_client().records)
        services.approve(settlement, self.mgr)
        settlement.refresh_from_db()
        self.assertEqual((settlement.status, settlement.sync_status, settlement.ns_internal_id),
                         ("approved", "not_needed", ""))
        self.assertEqual(len(ns_client.get_client().records), calls_before)
        self.assertFalse(services.can_reject(self.mgr, settlement))       # nothing missing in NetSuite
        from expenses import tasks
        tasks.retry_failed_pushes()                                       # never re-sent
        settlement.refresh_from_db()
        self.assertEqual(settlement.sync_status, "not_needed")

    def test_deleting_the_settlement_draft_brings_the_button_back(self):
        ca = self.paid_advance()
        settlement = services.create_settlement(ca, self.emp)
        self.web(self.emp).post(f"/reports/{settlement.pk}/delete/")
        ca = ExpenseReport.objects.get(pk=ca.pk)
        self.assertEqual(ca.settlement_state, "not_settled")
        self.assertTrue(services.can_create_settlement(self.emp, ca))


class CashAdvanceAPITests(CashAdvanceBase):
    def api(self, user):
        c = APIClient()
        c.force_authenticate(user)
        return c

    def test_api_flow(self):
        api = self.api(self.emp)
        types = api.get("/api/v1/transaction-types/").data
        self.assertEqual([t["kind"] for t in types], ["reimbursement", "petty_cash", "cash_advance"])
        created = api.post("/api/v1/reports/", {"employee": self.sam.pk, "tran_date": "2026-11-20", "purpose": "Taxi",
                                                "lines": [{"expense_date": "2026-11-19", "category": self.meals.pk,
                                                           "currency": self.usd.pk, "amount": "10"}]}, format="json").data
        self.assertEqual(created["kind"], "reimbursement")                 # default
        bad = api.post("/api/v1/reports/", {"employee": self.sam.pk, "tran_date": "2026-11-20", "purpose": "Zero",
                                            "lines": [{"expense_date": "2026-11-19", "category": self.meals.pk,
                                                       "currency": self.usd.pk, "amount": "0"}]}, format="json")
        self.assertEqual(bad.status_code, 400)

        ca = self.paid_advance()
        detail = api.get(f"/api/v1/reports/{ca.pk}/").data
        self.assertEqual((detail["kind"], detail["settlement_state"]), ("cash_advance", "not_settled"))
        self.assertTrue(detail["permissions"]["can_create_settlement"])
        resp = api.post(f"/api/v1/reports/{ca.pk}/create-settlement/")
        self.assertEqual(resp.status_code, 201, resp.data)
        sid = resp.data["id"]
        self.assertEqual((resp.data["is_settlement"], resp.data["settles"]), (True, ca.pk))
        self.assertEqual(api.get(f"/api/v1/reports/{ca.pk}/").data["settlement"], sid)
        line = resp.data["lines"][0]
        self.assertEqual(line["advance_amount"], line["amount"])

        url = f"/api/v1/reports/{sid}/lines/{line['id']}/"
        self.assertEqual(api.patch(url, {"amount": "0"}, format="json").status_code, 200)
        self.assertEqual(api.patch(url, {"category": self.meals.pk if line["category"] != self.meals.pk
                                         else self.hotel.pk}, format="json").status_code, 400)
        self.assertEqual(api.post(f"/api/v1/reports/{sid}/lines/", {"expense_date": "2026-11-19",
                         "category": self.meals.pk, "currency": self.usd.pk, "amount": "5"},
                         format="json").status_code, 403)
        self.assertEqual(api.delete(url).status_code, 403)
        self.assertEqual(api.patch(f"/api/v1/reports/{sid}/", {"lines": []}, format="json").status_code, 400)
        resp = api.patch(f"/api/v1/reports/{sid}/", {"return_payment_date": "2026-11-26"}, format="json")
        self.assertEqual(resp.data["return_payment_date"], "2026-11-26")
        up = api.post(f"/api/v1/reports/{sid}/return-proof/",
                      {"file": SimpleUploadedFile("transfer.pdf", b"%PDF-1.4")}, format="multipart")
        self.assertEqual(up.status_code, 200, up.data)
        self.assertEqual(up.data["return_proof"]["filename"], "transfer.pdf")
        self.assertLess(Decimal(up.data["amount_due"]), 0)
        ExpenseReport.objects.get(pk=sid).return_proof.delete()
