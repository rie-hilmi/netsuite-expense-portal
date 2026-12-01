"""Approve / reject from the e-mail (signed links) and bulk approval (web and API)."""
import re

from django.core import mail
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from . import services
from .email_actions import links
from .models import ApprovalRule, ApprovalRuleStep, ExpenseReport
from .tests import BaseCase, User


class EmailLinkTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.report = self.make_report()
        mail.outbox.clear()
        services.submit(self.report, self.emp_user)

    def link(self, action="approve", user=None):
        return links(self.report, user or self.mgr_user)[f"{action}_url"].replace("http://127.0.0.1:8000", "")

    def test_approval_email_has_personal_links(self):
        msg = mail.outbox[-1]
        self.assertEqual(msg.to, ["manager@example.com"])
        urls = re.findall(r"https?://\S+/email/(approve|reject)/\S+/", msg.body)
        self.assertEqual(urls, ["approve", "reject"])
        self.assertIn(">Approve</a>", msg.alternatives[0][0])

    def test_link_opens_a_confirmation_then_approves_without_login(self):
        url = self.link()
        page = self.client.get(url)                                       # e-mail scanners only GET
        self.assertContains(page, f"Approve {self.report.reference}")
        self.report.refresh_from_db()
        self.assertEqual(self.report.status, "pending_approval")
        resp = self.client.post(url)
        self.assertContains(resp, "fully approved")
        self.report.refresh_from_db()
        self.assertEqual((self.report.status, self.report.approved_by), ("approved", self.mgr_user))
        again = self.client.get(url)                                       # the report moved on
        self.assertEqual(again.status_code, 410)
        self.assertContains(again, "has moved on", status_code=410)

    def test_reject_needs_a_reason(self):
        url = self.link("reject")
        self.assertContains(self.client.post(url, {"reason": ""}), "Please give a reason", status_code=400)
        self.client.post(url, {"reason": "Add the hotel bill."})
        self.report.refresh_from_db()
        self.assertEqual((self.report.status, self.report.rejection_reason), ("draft", "Add the hotel bill."))

    def test_link_of_someone_else_or_tampered_or_expired(self):
        stranger = User.objects.create_user("x", "x@example.com", "pw")
        self.assertEqual(self.client.get(self.link(user=stranger)).status_code, 403)
        self.assertEqual(self.client.get(self.link()[:-6] + "abcde/").status_code, 410)
        with override_settings(EMAIL_ACTION_DAYS=0):
            resp = self.client.get(self.link())
            self.assertContains(resp, "expired", status_code=410)

    def test_next_step_needs_a_new_link(self):
        rule = ApprovalRule.objects.create(name="Two steps", priority=1)
        ApprovalRuleStep.objects.create(rule=rule, sequence=1, approver_type="supervisor", supervisor_level=1)
        ApprovalRuleStep.objects.create(rule=rule, sequence=2, approver_type="person", user=self.other_user)
        report = self.make_report()
        services.submit(report, self.emp_user)
        first = links(report, self.mgr_user)["approve_url"].replace("http://127.0.0.1:8000", "")
        self.client.post(first)
        report.refresh_from_db()
        self.assertEqual(report.status, "pending_approval")
        self.assertEqual(self.client.post(first).status_code, 410)          # step 1 is done
        second = links(report, self.other_user)["approve_url"].replace("http://127.0.0.1:8000", "")
        self.assertContains(self.client.post(second), "fully approved")


class BulkApprovalTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.reports = [self.make_report() for _ in range(3)]
        for r in self.reports:
            services.submit(r, self.emp_user)
        self.mine = self.make_report()                                       # not waiting for Alex

    def test_web_bulk_approve_and_reject(self):
        self.client.force_login(self.mgr_user)
        page = self.client.get(reverse("expenses:approval_list"))
        self.assertContains(page, "Approve selected")
        resp = self.client.post(reverse("expenses:approve_many"), {
            "action": "approve", "report": [self.reports[0].pk, self.reports[1].pk, self.mine.pk]}, follow=True)
        self.assertContains(resp, "Approved 2 reports")
        self.assertContains(resp, "Not waiting for your approval.")
        self.assertEqual(ExpenseReport.objects.filter(status="approved").count(), 2)
        resp = self.client.post(reverse("expenses:approve_many"), {"action": "reject", "report": [self.reports[2].pk]},
                                follow=True)
        self.assertContains(resp, "Please give a reason")
        self.client.post(reverse("expenses:approve_many"), {"action": "reject", "reason": "Duplicate",
                                                           "report": [self.reports[2].pk]})
        self.reports[2].refresh_from_db()
        self.assertEqual((self.reports[2].status, self.reports[2].rejection_reason), ("draft", "Duplicate"))

    def test_api_bulk(self):
        api = APIClient()
        api.force_authenticate(self.mgr_user)
        data = api.post("/api/v1/reports/bulk-approve/", {"ids": [r.pk for r in self.reports] + [self.mine.pk]},
                        format="json").json()
        self.assertEqual([d["ok"] for d in data], [True, True, True, False])
        self.assertEqual(data[0]["reference"], ExpenseReport.objects.get(pk=self.reports[0].pk).reference)
        self.assertEqual(api.post("/api/v1/reports/bulk-reject/", {"ids": [self.mine.pk]}, format="json").status_code,
                         400)
