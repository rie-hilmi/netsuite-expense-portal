"""Setup → Enable features, date and amount formats per subsidiary, and the record header links."""
import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import ValidationError
from django.test import Client, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from netsuite import client as ns_client
from netsuite.client import MockNetSuiteClient
from netsuite.sync import build_expense_report_payload, pull_reference_data
from tenants.features import FEATURES, all_flags, enabled
from tenants.models import Membership
from tenants.testing import TenantTestCase

from . import services
from .email_actions import links
from .models import (AllowanceRate, Currency, Employee, ExpenseCategory, ExpenseReport, ExpenseTransactionType,
                     Subsidiary)

User = get_user_model()


@override_settings(EXPENSE_MAX_AGE_DAYS=0)
class FeatureBase(TenantTestCase):
    def setUp(self):
        ns_client.reset_clients()
        self.mgr = User.objects.create_user("alex", "manager@example.com", "pw")
        self.emp = User.objects.create_user("sam", "employee@example.com", "pw")
        pull_reference_data(client=MockNetSuiteClient())
        self.sam = Employee.objects.get(user=self.emp, subsidiary__ns_id="1")
        self.usd = Currency.objects.get(symbol="USD")
        self.meals = ExpenseCategory.objects.get(name="Meals")
        ExpenseCategory.objects.update(requires_receipt=False)       # submit without uploading receipts
        self.admin = User.objects.create_user("ada", "admin@example.com", "pw")
        Membership.objects.filter(user=self.admin).update(is_admin=True)

    def turn_off(self, *keys):
        self.tenant.features = {**(self.tenant.features or {}), **{k: False for k in keys}}
        self.tenant.save()

    def report(self, kind="reimbursement", amount=Decimal("40")):
        report = ExpenseReport.objects.create(employee=self.sam, purpose="Lunch",
                                              transaction_type=ExpenseTransactionType.objects.get(kind=kind))
        report.apply_employee_segments()
        report.save()
        report.lines.create(category=self.meals, amount=amount, currency=self.usd,
                            expense_date=timezone.localdate(), memo="lunch")
        return report

    def web(self, user):
        c = Client()
        c.force_login(user)
        if user == self.emp:
            c.post("/subsidiary/", {"employee": self.sam.pk})
        return c

    def api(self, user):
        c = APIClient()
        c.force_authenticate(user)
        return c


class EnableFeaturesPageTests(FeatureBase):
    def test_everything_is_on_by_default(self):
        self.assertTrue(all(all_flags().values()))
        self.assertEqual(set(all_flags()), set(FEATURES))

    def test_only_account_administrators(self):
        self.assertEqual(self.web(self.emp).get("/setup/enable-features/").status_code, 403)
        resp = self.web(self.admin).get("/setup/enable-features/")
        self.assertContains(resp, "Classifications")
        self.assertContains(resp, 'name="feature_cash_advance" class="mt-0.5" checked')

    def test_save_turns_features_off_and_records_history(self):
        on = {f"feature_{k}": "on" for k in FEATURES if k not in ("budgets", "locations")}
        resp = self.web(self.admin).post("/setup/enable-features/", on, follow=True)
        self.assertContains(resp, "Saved: Locations off, Budgets off.")
        self.tenant.refresh_from_db()
        self.assertFalse(enabled("budgets", self.tenant))
        self.assertFalse(enabled("locations", self.tenant))
        self.assertTrue(enabled("departments", self.tenant))
        self.assertEqual(self.tenant.history.first().history_change_reason, "Enable features")

    def test_email_approval_needs_approvals(self):
        self.turn_off("approvals")
        self.assertFalse(enabled("email_approval"))

    def test_shows_what_is_in_use(self):
        services.submit(self.report(), self.emp)
        self.assertContains(self.web(self.admin).get("/setup/enable-features/"),
                            "1 report(s) pending approval")


class ApprovalFeatureTests(FeatureBase):
    def test_off_approves_at_submission(self):
        self.turn_off("approvals")
        report = self.report()
        services.submit(report, self.emp)
        report.refresh_from_db()
        self.assertEqual(report.status, ExpenseReport.Status.APPROVED)
        self.assertIsNone(report.approved_by)
        self.assertFalse(report.approval_steps.exists())
        self.assertTrue(any("approved automatically" in (h.history_change_reason or "")
                            for h in report.history.all()))

    def test_off_hides_menu_and_setup(self):
        self.turn_off("approvals")
        menu = self.web(self.emp).get("/").context["menu"]
        labels = [i["label"] for g in menu for i in g["items"]]
        self.assertNotIn("Approvals", labels)
        self.assertNotIn("Out of office", labels)
        self.assertEqual(self.web(self.emp).get("/out-of-office/").status_code, 404)
        self.assertEqual(self.api(self.emp).get("/api/v1/delegations/").status_code, 404)

    def test_email_approval_off_sends_no_links(self):
        report = self.report()
        self.assertIn("approve_url", links(report, self.mgr))
        self.turn_off("email_approval")
        self.assertEqual(links(report, self.mgr), {})


class TransactionKindTests(FeatureBase):
    def test_cash_advance_off(self):
        self.turn_off("cash_advance")
        kinds = {t["kind"] for t in self.api(self.emp).get("/api/v1/transaction-types/").json()}
        self.assertEqual(kinds, {"reimbursement", "petty_cash"})
        form = self.web(self.emp).get("/reports/new/").context["form"]
        self.assertNotIn("cash_advance", {t.kind for t in form.fields["transaction_type"].queryset})
        ca = ExpenseTransactionType.objects.get(kind="cash_advance")
        resp = self.api(self.emp).post("/api/v1/reports/", {
            "employee": self.sam.pk, "purpose": "Trip", "tran_date": timezone.localdate().isoformat(),
            "transaction_type": ca.pk, "lines": []}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("turned off", str(resp.json()))

    def test_existing_draft_keeps_its_type(self):
        draft = self.report(kind="petty_cash")
        self.turn_off("petty_cash")
        form = self.web(self.emp).get(f"/reports/{draft.pk}/edit/").context["form"]
        self.assertIn(draft.transaction_type, form.fields["transaction_type"].queryset)


class SegmentFeatureTests(FeatureBase):
    def test_off_segment_is_left_empty_and_not_sent(self):
        self.assertIsNotNone(self.sam.department_id)
        self.turn_off("departments")
        report = self.report()
        self.assertIsNone(report.department_id)
        payload = build_expense_report_payload(report)
        self.assertNotIn("department", payload)
        self.assertNotIn("department", payload["expense"]["items"][0])
        resp = self.web(self.emp).get(f"/reports/{report.pk}/")
        self.assertNotContains(resp, "Department:")
        self.assertContains(resp, "Class:")

    def test_off_segment_leaves_setup_forms(self):
        self.turn_off("locations")
        superuser = User.objects.create_superuser("root", "root@example.com", "pw")
        form = self.web(superuser).get("/setup/budgets/new/").context["form"]
        self.assertNotIn("location", form.fields)
        self.assertIn("department", form.fields)
        self.assertEqual(self.web(superuser).get("/setup/locations/").status_code, 403)


class OtherFeatureTests(FeatureBase):
    def test_comments_off(self):
        report = self.report()
        self.turn_off("comments")
        with self.assertRaises(ValidationError):
            services.add_comment(report, self.emp, "Hello")
        self.assertNotContains(self.web(self.emp).get(f"/reports/{report.pk}/"), 'id="comments"')
        self.assertEqual(self.api(self.emp).get(f"/api/v1/reports/{report.pk}/comments/").status_code, 404)

    def test_saved_searches_off(self):
        self.turn_off("saved_searches")
        self.assertEqual(self.web(self.emp).get("/searches/").status_code, 404)
        self.assertNotIn("Searches", [g["label"] for g in self.web(self.emp).get("/").context["menu"]])
        self.assertEqual(self.api(self.emp).get("/api/v1/saved-searches/").status_code, 404)

    def test_corporate_cards_off(self):
        self.turn_off("corporate_cards")
        self.assertEqual(self.web(self.emp).get("/cards/").status_code, 404)
        self.assertEqual(self.api(self.emp).get("/api/v1/card-transactions/").status_code, 404)

    def test_mileage_off(self):
        AllowanceRate.objects.create(name="Car", kind="mileage", rate=Decimal("0.5"), currency=self.usd,
                                     category=self.meals)
        self.turn_off("mileage_per_diem")
        resp = self.web(self.emp).get("/reports/new/")
        self.assertNotIn("allowance_rate", resp.context["formset"].empty_form.fields)
        self.assertNotContains(resp, "id=\"id_lines-__prefix__-allowance_rate\"")
        self.assertEqual(self.api(self.emp).get("/api/v1/allowance-rates/").status_code, 404)

    def test_recurring_off(self):
        from .tasks import create_recurring_reports

        report = self.report()
        self.assertContains(self.web(self.emp).get(f"/reports/{report.pk}/"), "Repeat monthly")
        self.turn_off("recurring_reports")
        self.assertNotContains(self.web(self.emp).get(f"/reports/{report.pk}/"), "Repeat monthly")
        self.assertEqual(self.web(self.emp).get("/recurring/").status_code, 404)
        self.assertIn("turned off", create_recurring_reports.__wrapped__())

    def test_expense_delegates_off(self):
        other = Employee.objects.exclude(pk=self.sam.pk).filter(is_active=True).first()
        other.expense_delegates.add(self.emp)
        self.assertIn(other, services.enterable_employees(self.emp))
        self.turn_off("expense_delegates")
        self.assertNotIn(other, services.enterable_employees(self.emp))
        self.assertFalse(services.acts_for(self.emp, other))

    def test_me_lists_features(self):
        self.turn_off("budgets")
        features = self.api(self.emp).get("/api/v1/me/").json()["features"]
        self.assertFalse(features["budgets"])
        self.assertTrue(features["cash_advance"])


class SubsidiaryFormatTests(FeatureBase):
    def setUp(self):
        super().setUp()
        self.sub = Subsidiary.objects.get(pk=self.sam.subsidiary_id)
        self.day = datetime.date(2026, 3, 9)

    def test_pages_use_the_subsidiary_formats(self):
        report = self.report(amount=Decimal("1234.5"))
        ExpenseReport.objects.filter(pk=report.pk).update(tran_date=self.day)
        resp = self.web(self.emp).get("/")
        self.assertContains(resp, "1,234.50")
        self.sub.date_format, self.sub.number_format = "d/m/Y", "1.234,56"
        self.sub.save()
        resp = self.web(self.emp).get("/")
        self.assertContains(resp, "1.234,50")
        self.assertContains(resp, "09/03/2026")
        self.assertContains(resp, 'data-decimal="," data-group="."')

    def test_emails_use_the_report_subsidiary_formats(self):
        self.sub.number_format = "1'234.56"
        self.sub.save()
        services.submit(self.report(amount=Decimal("2500")), self.emp)
        self.assertTrue(mail.outbox)
        self.assertIn("2&#x27;500.00", mail.outbox[-1].alternatives[0][0])

    def test_formats_are_edited_on_the_subsidiary(self):
        superuser = User.objects.create_superuser("root", "root@example.com", "pw")
        form = self.web(superuser).get(f"/setup/subsidiaries/{self.sub.pk}/").context["form"]
        self.assertIn("date_format", form.fields)
        self.assertFalse(form.fields["date_format"].disabled)


class RecordHeaderLinkTests(FeatureBase):
    def test_list_and_search_links(self):
        report = self.report()
        for url in ("/reports/new/", f"/reports/{report.pk}/", f"/reports/{report.pk}/edit/"):
            resp = self.web(self.emp).get(url)
            self.assertContains(resp, 'class="record-nav"')
            self.assertContains(resp, '<a href="/"><i class="bi bi-list-ul"></i> List</a>', html=False)
            self.assertContains(resp, 'href="/searches/"')
        self.turn_off("saved_searches")
        self.assertNotContains(self.web(self.emp).get(f"/reports/{report.pk}/"), 'href="/searches/"><i')

    def test_login_lands_on_dashboard(self):
        resp = Client().post("/accounts/login/", {"username": "alex", "password": "pw"})
        self.assertRedirects(resp, "/dashboard/", fetch_redirect_response=False)
