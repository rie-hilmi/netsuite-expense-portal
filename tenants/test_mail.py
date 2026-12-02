"""Bounce and complaint handling (tenants/mail.py)."""
import json

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.mail import EmailMessage
from django.test import override_settings
from django.urls import reverse

from .mail import suppress
from .models import EmailSuppression, Membership
from .testing import TenantTestCase

User = get_user_model()
SUPPRESSING = dict(EMAIL_BACKEND="tenants.mail.SuppressingBackend",
                   EMAIL_DELIVERY_BACKEND="django.core.mail.backends.locmem.EmailBackend")


@override_settings(EMAIL_WEBHOOK_TOKEN="hook-secret")
class WebhookTests(TenantTestCase):
    def post(self, provider, body, token="hook-secret"):
        return self.client.post(f"/webhooks/email/{provider}/{token}/", data=json.dumps(body),
                                content_type="application/json")

    def test_wrong_token(self):
        self.assertEqual(self.post("postmark", {}, token="nope").status_code, 403)

    @override_settings(EMAIL_WEBHOOK_TOKEN="")
    def test_off_without_token(self):
        self.assertEqual(self.post("postmark", {}, token="x").status_code, 403)

    def test_postmark(self):
        self.post("postmark", {"RecordType": "Bounce", "Type": "HardBounce", "Email": "Ann@Example.com",
                               "Description": "No such mailbox"})
        self.post("postmark", {"RecordType": "Bounce", "Type": "SoftBounce", "Email": "soft@example.com"})
        self.post("postmark", {"RecordType": "SpamComplaint", "Email": "spam@example.com"})
        self.assertEqual(dict(EmailSuppression.objects.values_list("email", "reason")),
                         {"ann@example.com": "bounce", "spam@example.com": "complaint"})

    def test_sendgrid(self):
        self.post("sendgrid", [{"event": "bounce", "type": "bounce", "email": "a@example.com", "reason": "550"},
                               {"event": "bounce", "type": "blocked", "email": "b@example.com"},
                               {"event": "spamreport", "email": "c@example.com"},
                               {"event": "delivered", "email": "d@example.com"}])
        self.assertEqual(sorted(EmailSuppression.objects.values_list("email", flat=True)),
                         ["a@example.com", "c@example.com"])

    def test_mailgun(self):
        self.post("mailgun", {"event-data": {"event": "failed", "severity": "permanent", "recipient": "a@example.com",
                                             "delivery-status": {"description": "Unknown user"}}})
        self.post("mailgun", {"event-data": {"event": "failed", "severity": "temporary", "recipient": "b@example.com"}})
        self.assertEqual(list(EmailSuppression.objects.values_list("email", "detail")),
                         [("a@example.com", "Unknown user")])

    def test_ses(self):
        message = {"notificationType": "Bounce", "bounce": {"bounceType": "Permanent", "bouncedRecipients": [
            {"emailAddress": "a@example.com", "diagnosticCode": "smtp; 550"}]}}
        self.post("ses", {"Type": "Notification", "Message": json.dumps(message)})
        self.post("ses", {"Type": "Notification", "Message": json.dumps(
            {"notificationType": "Complaint", "complaint": {"complainedRecipients": [{"emailAddress": "c@example.com"}]}})})
        self.assertEqual(EmailSuppression.objects.count(), 2)

    def test_ses_confirmation_only_amazon(self):
        r = self.post("ses", {"Type": "SubscriptionConfirmation", "SubscribeURL": "https://evil.example.com/x"})
        self.assertEqual(r.json(), {"confirmed": False})

    def test_bad_json(self):
        r = self.client.post("/webhooks/email/postmark/hook-secret/", data="nope", content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.post("other", {}).status_code, 404)


@override_settings(**SUPPRESSING)
class BackendTests(TenantTestCase):
    def test_suppressed_recipients_dropped(self):
        suppress("bad@example.com", "bounce")
        EmailMessage("Hi", "x", to=["Bad <BAD@example.com>", "good@example.com"], cc=["bad@example.com"]).send()
        EmailMessage("Only bad", "x", to=["bad@example.com"]).send()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["good@example.com"])
        self.assertEqual(mail.outbox[0].cc, [])


class DisplayTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user("adm@example.com", "adm@example.com", "pw")
        Membership.objects.filter(user=self.admin).update(is_admin=True)
        self.client.force_login(self.admin)

    def test_banner_users_list_and_clear(self):
        member = User.objects.create_user("m@example.com", "m@example.com", "pw")
        suppress("m@example.com", "bounce", "Mailbox full forever")
        suppress("adm@example.com", "complaint")
        suppress("stranger@example.com", "bounce")             # not in this account
        r = self.client.get(reverse("expenses:setup_list", args=["users"]))
        self.assertContains(r, "m@example.com (bounces)")
        self.assertContains(r, "E-mails to adm@example.com bounce")
        r = self.client.get(reverse("tenants:account_settings"))
        self.assertContains(r, "Mailbox full forever")
        self.assertNotContains(r, "stranger@example.com")
        self.client.post(reverse("tenants:account_settings"), {"action": "clear_email", "email": "stranger@example.com"})
        self.assertTrue(EmailSuppression.objects.filter(email="stranger@example.com").exists())
        self.client.post(reverse("tenants:account_settings"), {"action": "clear_email", "email": "m@example.com"})
        self.assertFalse(EmailSuppression.objects.filter(email="m@example.com").exists())
        self.assertTrue(member.pk)
