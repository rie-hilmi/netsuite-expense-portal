"""Comments on reports (Communication): who may comment, who is told, web and API."""
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from rest_framework.test import APIClient

from . import services
from .tests import BaseCase, User


class CommentTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.report = self.make_report()
        services.submit(self.report, self.emp_user)
        mail.outbox.clear()

    def test_conversation_between_employee_and_approver(self):
        services.add_comment(self.report, self.emp_user, "The taxi receipt is on line 2.")
        self.assertEqual(mail.outbox[-1].to, ["manager@example.com"])            # the current approver
        self.assertIn("New comment on", mail.outbox[-1].subject)
        self.assertIn("The taxi receipt is on line 2.", mail.outbox[-1].body)
        services.add_comment(self.report, self.mgr_user, "Thanks, approving now.")
        self.assertEqual(mail.outbox[-1].to, ["employee@example.com"])           # not the author
        self.assertEqual([c.text for c in self.report.comments.all()],
                         ["The taxi receipt is on line 2.", "Thanks, approving now."])

    def test_only_people_who_may_open_the_report(self):
        stranger = User.objects.create_user("x", "x@example.com", "pw")
        with self.assertRaises(PermissionDenied):
            services.add_comment(self.report, stranger, "Hello")
        with self.assertRaises(ValidationError):
            services.add_comment(self.report, self.emp_user, "   ")
        self.client.force_login(stranger)
        resp = self.client.post(reverse("expenses:report_comment", args=[self.report.pk]), {"text": "Hi"})
        self.assertEqual(resp.status_code, 404)

    def test_detail_page_and_form(self):
        self.client.force_login(self.mgr_user)
        url = reverse("expenses:report_comment", args=[self.report.pk])
        resp = self.client.post(url, {"text": "Which client was this for?"})
        self.assertRedirects(resp, reverse("expenses:report_detail", args=[self.report.pk]) + "#comments",
                             fetch_redirect_response=False)
        page = self.client.get(reverse("expenses:report_detail", args=[self.report.pk]))
        self.assertContains(page, "Communication")
        self.assertContains(page, "Which client was this for?")

    def test_api(self):
        api = APIClient()
        api.force_authenticate(self.emp_user)
        url = f"/api/v1/reports/{self.report.pk}/comments/"
        resp = api.post(url, {"text": "Added the receipt."}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        data = api.get(url).json()
        self.assertEqual([c["text"] for c in data], ["Added the receipt."])
        self.assertEqual(api.post(url, {"text": ""}, format="json").status_code, 400)
