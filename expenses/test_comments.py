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


class MentionAndReplyTests(BaseCase):
    """@ tags (only people who can open the report; their own e-mail) and one-level replies."""

    def setUp(self):
        super().setUp()
        from .models import ApprovalGroup

        self.report = self.make_report()
        services.submit(self.report, self.emp_user)
        from tenants.testing import restrict

        self.fin = User.objects.create_user("fin", "fin@example.com", "pw", first_name="Fina", last_name="Nance")
        ApprovalGroup.finance().members.add(self.fin)
        self.fin = restrict(self.fin, "none")          # Finance role: sees every report
        mail.outbox.clear()

    def name(self, user):
        return services.display_name(user)

    def test_mentionable_people(self):
        people = services.mentionable(self.report, self.emp_user)
        emails = {u.email for u in people}
        self.assertIn("manager@example.com", emails)          # the approver
        self.assertIn("fin@example.com", emails)              # Finance, who sees every report
        self.assertNotIn("employee@example.com", emails)      # not the writer
        self.assertNotIn("eve@example.com", emails)           # cannot open the report

    def test_tag_sends_its_own_email(self):
        text = f"@{self.name(self.fin)} can you check the rate?"
        comment = services.add_comment(self.report, self.emp_user, text, mentions=[self.fin.pk])
        self.assertEqual(list(comment.mentions.all()), [self.fin])
        tagged = [m for m in mail.outbox if m.to == ["fin@example.com"]]
        self.assertEqual(len(tagged), 1)
        self.assertIn("mentioned you", tagged[0].subject)
        others = [m for m in mail.outbox if "New comment" in m.subject]
        self.assertEqual([m.to for m in others], [["manager@example.com"]])    # Fina is not e-mailed twice
        # from now on Fina follows the conversation
        mail.outbox.clear()
        services.add_comment(self.report, self.mgr_user, "Looks fine to me.")
        self.assertIn("fin@example.com", {a for m in mail.outbox for a in m.to})

    def test_tag_needs_the_name_and_access(self):
        comment = services.add_comment(self.report, self.emp_user, "no name here", mentions=[self.fin.pk])
        self.assertFalse(comment.mentions.exists())                            # removed from the text
        comment = services.add_comment(self.report, self.emp_user, f"@{self.name(self.other_user)} hi",
                                       mentions=[self.other_user.pk])
        self.assertFalse(comment.mentions.exists())                            # cannot open the report
        self.assertFalse([m for m in mail.outbox if m.to == ["eve@example.com"]])

    def test_replies_are_one_level(self):
        first = services.add_comment(self.report, self.emp_user, "Question")
        reply = services.add_comment(self.report, self.mgr_user, "Answer", parent=first.pk)
        nested = services.add_comment(self.report, self.emp_user, "Thanks", parent=reply)
        self.assertEqual((reply.parent, nested.parent), (first, first))
        self.assertIn("replied", mail.outbox[-1].body)
        other = self.make_report()
        foreign = services.add_comment(other, self.emp_user, "Elsewhere")
        with self.assertRaises(ValidationError):
            services.add_comment(self.report, self.emp_user, "x", parent=foreign.pk)

    def test_page_reply_and_tag(self):
        self.client.force_login(self.mgr_user)
        first = services.add_comment(self.report, self.emp_user, "Question")
        page = self.client.get(reverse("expenses:report_detail", args=[self.report.pk]))
        self.assertContains(page, 'id="mention-people"')
        self.assertNotContains(page, "Fina Nance")       # the list loads only when someone types @
        people = self.client.get(reverse("expenses:comment_people", args=[self.report.pk])).json()
        self.assertIn("Fina Nance", [p["name"] for p in people])
        self.assertContains(page, f'id="reply-{first.pk}"')
        self.client.post(reverse("expenses:report_comment", args=[self.report.pk]),
                         {"text": f"@{self.name(self.fin)} please look", "mention": [self.fin.pk],
                          "parent": first.pk})
        page = self.client.get(reverse("expenses:report_detail", args=[self.report.pk]))
        self.assertContains(page, f'<span class="mention">@{self.name(self.fin)}</span> please look')
        self.assertEqual(self.report.comments.get(text__endswith="please look").parent, first)
        resp = self.client.post(reverse("expenses:report_comment", args=[self.report.pk]),
                                {"text": "x", "parent": "abc"}, follow=True)
        self.assertContains(resp, "not on this report")

    def test_tag_is_escaped(self):
        comment = services.add_comment(self.report, self.emp_user, f"<b>@{self.name(self.fin)}</b>",
                                       mentions=[self.fin.pk])
        from .templatetags.portal_extras import comment_text

        html = comment_text(comment)
        self.assertIn("&lt;b&gt;", html)
        self.assertIn('<span class="mention">', html)

    def test_api(self):
        api = APIClient()
        api.force_authenticate(self.emp_user)
        people = api.get(f"/api/v1/reports/{self.report.pk}/comments/people/").json()
        self.assertIn("Fina Nance", [p["name"] for p in people])
        url = f"/api/v1/reports/{self.report.pk}/comments/"
        first = api.post(url, {"text": "Question"}, format="json").json()
        resp = api.post(url, {"text": f"@{self.name(self.fin)} see above", "parent": first["id"],
                              "mentions": [self.fin.pk]}, format="json")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual((resp.json()["parent"], resp.json()["mentions"]), (first["id"], [self.fin.pk]))
