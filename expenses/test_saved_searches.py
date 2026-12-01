"""Saved searches: criteria, results, summaries, audience, visibility, ready-made searches, pages and API."""
import json
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from tenants.testing import grant, restrict

from . import searches
from .models import (
    CustomField, CustomFieldOption, Department, ExpenseReport, ExpenseTransactionType, SavedSearch,
)
from .tests import BaseCase, User


def search(name="S", search_type="report", criteria=(), columns=None, sort=(), **kw):
    return SavedSearch.objects.create(
        name=name, search_type=search_type, criteria=list(criteria), sort=list(sort),
        columns=columns or [{"field": "number", "label": "", "summary": ""}], **kw)


class Base(BaseCase):
    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()
        self.finance = restrict(User.objects.create_user("fin", "fin@example.com", "pw"), "none")

    def numbers(self, s, user=None):
        return [r["values"][0] for r in searches.run(s, user or self.finance).rows]

    def set(self, report, **fields):
        ExpenseReport.objects.filter(pk=report.pk).update(**fields)
        report.refresh_from_db()
        return report


class ReadyMadeTests(Base):
    def test_every_account_starts_with_the_ready_made_searches(self):
        names = set(SavedSearch.objects.values_list("name", flat=True))
        self.assertEqual(names, {"Pending approval by approver", "Spending by department this month",
                                 "Failed NetSuite postings", "Cash Advance Aging"})
        self.assertTrue(all(s.audience == "everyone" for s in SavedSearch.objects.all()))

    def test_cash_advance_aging(self):
        advance_type = ExpenseTransactionType.objects.get(kind="cash_advance")
        rows = {}
        for days in (10, 45, 75, 120):
            r = self.make_report(transaction_type=advance_type)
            rows[days] = self.set(r, status="paid", paid_date=self.today - timedelta(days=days))
        draft = self.make_report(transaction_type=advance_type)                      # not paid: not aging
        settled = self.set(self.make_report(transaction_type=advance_type), status="paid",
                           paid_date=self.today - timedelta(days=30))
        ExpenseReport.objects.create(employee=self.employee, purpose="st", is_settlement=True, settles=settled,
                                     transaction_type=advance_type, status="approved")
        pending = self.set(self.make_report(transaction_type=advance_type), status="paid",
                           paid_date=self.today - timedelta(days=5))
        ExpenseReport.objects.create(employee=self.employee, purpose="st2", is_settlement=True, settles=pending,
                                     transaction_type=advance_type, status="pending_approval")

        aging = SavedSearch.objects.get(ready_made_key="cash-advance-aging")
        result = searches.run(aging, self.finance)
        by_number = {r["values"][0]: r["values"] for r in result.rows}
        labels = [c.label for c in result.columns]
        days, bucket = labels.index("Days outstanding"), labels.index("Aging")
        self.assertEqual({by_number[rows[d].reference][days] for d in rows} | {5}, {10, 45, 75, 120, 5})
        self.assertEqual(by_number[rows[10].reference][bucket], "0–30 days")
        self.assertEqual(by_number[rows[45].reference][bucket], "31–60 days")
        self.assertEqual(by_number[rows[75].reference][bucket], "61–90 days")
        self.assertEqual(by_number[rows[120].reference][bucket], "Over 90 days")
        self.assertIn(pending.reference, by_number)                       # settlement not approved yet
        self.assertNotIn(settled.reference, by_number)                    # settled
        self.assertNotIn(draft.reference, by_number)
        self.assertEqual([r["values"][0] for r in result.rows][0], rows[120].reference)   # oldest first

    def test_pending_approval_by_approver_groups_by_a_computed_column(self):
        from . import services

        for amount in ("100", "50"):
            r = self.make_report()
            services.submit(r, self.emp_user)
        result = searches.run(SavedSearch.objects.get(ready_made_key="pending-approval-by-approver"),
                              self.finance)
        self.assertEqual(len(result.rows), 1)
        approver, currency, count, total = result.rows[0]["values"][:4]
        self.assertEqual((approver, count), ("Alex Manager", 2))
        self.assertEqual(total, Decimal("310.00"))                        # 2 × (100 + 50 × 1.1)


class CriteriaTests(Base):
    def test_text_number_date_and_list_conditions(self):
        a = self.set(self.make_report(tran_date=self.today - timedelta(days=3)), purpose="Client visit Bandung")
        b = self.set(self.make_report(tran_date=self.today - timedelta(days=40)), purpose="Team lunch",
                     status="approved")
        self.assertEqual(self.numbers(search("t1", criteria=[{"field": "purpose", "op": "contains",
                                                              "value": "bandung"}])), [a.reference])
        self.assertEqual(self.numbers(search("t2", criteria=[{"field": "tran_date", "op": "relative",
                                                              "value": "last_7_days"}])), [a.reference])
        within = [str(self.today - timedelta(days=45)), str(self.today - timedelta(days=30))]
        self.assertEqual(self.numbers(search("t3", criteria=[{"field": "tran_date", "op": "within",
                                                              "value": within}])), [b.reference])
        self.assertEqual(self.numbers(search("t4", criteria=[{"field": "status", "op": "any_of",
                                                              "value": ["approved"]}])), [b.reference])
        self.assertEqual(self.numbers(search("t5", criteria=[{"field": "total", "op": "between",
                                                              "value": ["150", "160"]}])), [b.reference, a.reference])

    def test_none_of_includes_empty_and_department_children(self):
        sales = Department.objects.get(name="Sales")
        east = Department.objects.get(name="Sales East")
        a = self.make_report()                                          # Sales
        b = self.make_report()
        self.set(b, department=east)
        c = self.make_report()
        self.set(c, department=None)
        only_sales = [{"field": "department", "op": "any_of", "value": [str(sales.pk)]}]
        with_children = [{"field": "department", "op": "any_of_tree", "value": [str(sales.pk)]}]
        not_sales = [{"field": "department", "op": "none_of", "value": [str(sales.pk)]}]
        self.assertEqual(set(self.numbers(search("d1", criteria=only_sales))), {a.reference})
        self.assertEqual(set(self.numbers(search("d2", criteria=with_children))), {a.reference, b.reference})
        self.assertEqual(set(self.numbers(search("d3", criteria=not_sales))), {b.reference, c.reference})

    def test_days_since_paid_and_custom_list_field(self):
        old = self.set(self.make_report(custom_values={"cc": {"id": "2", "label": "Sales East"}}), status="paid",
                       paid_date=self.today - timedelta(days=70))     # stored like the report form does
        self.set(self.make_report(custom_values={"cc": "1"}), status="paid", paid_date=self.today - timedelta(days=5))
        field = CustomField.objects.create(scope="header", key="cc", label="Cost center", field_type="list")
        CustomFieldOption.objects.create(field=field, value="2", label="Sales East")
        s = search("c1", criteria=[{"field": "days_since_paid", "op": "gt", "value": "60"}],
                   columns=[{"field": "number", "label": "", "summary": ""},
                            {"field": "cf_header_cc", "label": "", "summary": ""}])
        result = searches.run(s, self.finance)
        self.assertEqual([r["values"] for r in result.rows], [[old.reference, "Sales East"]])
        s2 = search("c2", criteria=[{"field": "cf_header_cc", "op": "any_of", "value": ["2"]}])
        self.assertEqual(self.numbers(s2), [old.reference])

    def test_line_search(self):
        r = self.make_report()
        s = search("l1", search_type="line", criteria=[{"field": "line_currency", "op": "any_of",
                                                        "value": [str(self.eur.pk)]}],
                   columns=[{"field": "number", "label": "", "summary": ""},
                            {"field": "base_amount", "label": "", "summary": ""},
                            {"field": "category", "label": "", "summary": ""}])
        result = searches.run(s, self.finance)
        self.assertEqual([row["values"] for row in result.rows], [[r.reference, Decimal("55.00"), "Meals"]])
        self.assertEqual(result.rows[0]["pk"], r.pk)


class SummaryAndValidationTests(Base):
    def test_summary_with_total(self):
        self.make_report()
        self.make_report()
        s = search("sum", columns=[{"field": "department", "label": "", "summary": "group"},
                                   {"field": "number", "label": "Reports", "summary": "count"},
                                   {"field": "total", "label": "", "summary": "sum"}])
        result = searches.run(s, self.finance)
        self.assertEqual(result.rows[0]["values"], ["Sales", 2, Decimal("310.00")])
        self.assertEqual(result.total, ["Total", 2, Decimal("310.00")])

    def test_definition_is_checked(self):
        with self.assertRaises(ValidationError) as ctx:
            searches.clean_definition("report", [{"field": "tran_date", "op": "on", "value": "31-12-2026"},
                                                 {"field": "nope", "op": "is", "value": "x"}],
                                      [{"field": "purpose", "summary": "sum"},
                                       {"field": "number", "summary": ""}], [])
        text = " ".join(ctx.exception.messages)
        self.assertIn("is not a date", text)
        self.assertIn("choose a field", text)
        self.assertIn("needs a number field", text)


class AudienceAndVisibilityTests(Base):
    def test_results_never_exceed_what_the_runner_may_see(self):
        mine = self.make_report()
        rina = User.objects.get(email="staff@example.com") if User.objects.filter(email="staff@example.com").exists() \
            else self.other_user
        s = search("all", audience="everyone")
        self.assertEqual(self.numbers(s, self.emp_user), [mine.reference])
        self.assertEqual(self.numbers(s, rina), [])

    def test_private_and_role_audiences(self):
        private = search("p", owner=self.emp_user)
        by_role = search("r", audience="roles")
        role = self.finance.memberships.get().roles.get()
        by_role.roles.add(role)
        self.assertIn(private, searches.available(self.emp_user))
        self.assertNotIn(private, searches.available(self.other_user))
        from tenants.context import activate_role
        activate_role(self.finance, str(role.pk))
        self.assertIn(by_role, searches.available(self.finance))
        self.assertNotIn(by_role, searches.available(self.other_user))

    def test_without_publish_permission_searches_stay_private(self):
        user = grant(self.other_user, "add_savedsearch")    # one login without an employee record
        self.client.force_login(user)
        resp = self.client.post(reverse("expenses:search_add"), {
            "name": "Mine", "search_type": "report", "audience": "everyone",
            "criteria": "[]", "columns": json.dumps([{"field": "number", "label": "", "summary": ""}]),
            "sort": "[]"})
        self.assertEqual(resp.status_code, 200)      # 'everyone' is not a choice for them
        resp = self.client.post(reverse("expenses:search_add"), {
            "name": "Mine", "search_type": "report", "audience": "private",
            "criteria": "[]", "columns": json.dumps([{"field": "number", "label": "", "summary": ""}]),
            "sort": "[]"})
        self.assertEqual(resp.status_code, 302)
        s = SavedSearch.objects.get(name="Mine")
        self.assertEqual((s.audience, s.owner), ("private", user))
        self.assertTrue(searches.can_change(user, s))
        self.assertFalse(searches.can_change(user, SavedSearch.objects.get(ready_made_key="cash-advance-aging")))


class PageAndApiTests(Base):
    def setUp(self):
        super().setUp()
        self.finance = grant(self.finance, "add_savedsearch", "change_savedsearch", "delete_savedsearch",
                             "view_savedsearch")
        self.client.force_login(self.finance)

    def test_create_run_export_and_menu(self):
        self.set(self.make_report(), purpose="Trip to Bandung")
        resp = self.client.get(reverse("expenses:search_add"))
        self.assertContains(resp, 'id="search-meta"')
        resp = self.client.post(reverse("expenses:search_add"), {
            "name": "Bandung trips", "search_type": "report", "audience": "everyone", "show_in_menu": "on",
            "save_run": "1",
            "criteria": json.dumps([{"field": "purpose", "op": "contains", "value": "bandung"}]),
            "columns": json.dumps([{"field": "number", "label": "", "summary": ""},
                                   {"field": "total", "label": "Amount", "summary": ""}]),
            "sort": json.dumps([{"field": "tran_date", "desc": True}])})
        s = SavedSearch.objects.get(name="Bandung trips")
        self.assertRedirects(resp, reverse("expenses:search_run", args=[s.pk]))
        page = self.client.get(reverse("expenses:search_run", args=[s.pk]))
        self.assertContains(page, "Purpose contains bandung")
        self.assertContains(page, "155.00")
        self.assertContains(page, f'href="{reverse("expenses:search_run", args=[s.pk])}"')   # in the menu
        csv = self.client.get(reverse("expenses:search_csv", args=[s.pk])).content.decode()
        self.assertEqual(csv.splitlines()[0], "Number,Amount")
        self.assertIn("155.00", csv)

    def test_invalid_definition_is_shown_again(self):
        resp = self.client.post(reverse("expenses:search_add"), {
            "name": "Bad", "search_type": "report", "audience": "private", "criteria": "[]",
            "columns": "[]", "sort": "[]"})
        self.assertContains(resp, "Add at least one result column.")
        self.assertFalse(SavedSearch.objects.filter(name="Bad").exists())

    def test_others_cannot_edit_or_run_private_searches(self):
        private = search("Private", owner=self.finance)
        self.client.force_login(self.other_user)
        self.assertEqual(self.client.get(reverse("expenses:search_run", args=[private.pk])).status_code, 404)
        aging = SavedSearch.objects.get(ready_made_key="cash-advance-aging")
        self.assertEqual(self.client.get(reverse("expenses:search_run", args=[aging.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("expenses:search_edit", args=[aging.pk])).status_code, 403)

    def test_api(self):
        self.make_report()
        api = APIClient()
        api.force_authenticate(self.finance)
        listing = api.get("/api/v1/saved-searches/").json()
        self.assertEqual(len(listing), 4)
        s = search("API", columns=[{"field": "number", "label": "", "summary": ""},
                                   {"field": "total", "label": "", "summary": ""}])
        data = api.get(f"/api/v1/saved-searches/{s.pk}/results/").json()
        self.assertEqual([c["key"] for c in data["columns"]], ["number", "total"])
        self.assertEqual(data["rows"][0]["values"][1], "155.00")
        self.assertEqual(data["count"], 1)
