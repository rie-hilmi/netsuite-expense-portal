"""Every notification renders in every language (template mistakes only show when an e-mail is sent)."""
from datetime import date

from django.core import mail
from django.test import override_settings

from tenants.i18n import set_user_language

from . import notifications, services
from .models import ExpenseReport
from .tests import BaseCase


@override_settings(EMAIL_NOTIFICATIONS=True)
class EveryEmailRendersTests(BaseCase):
    def test_all_events_in_both_languages(self):
        report = self.make_report()
        services.submit(report, self.emp_user)
        comment = services.add_comment(report, self.mgr_user, "Question")
        reply = services.add_comment(report, self.emp_user, "Answer", parent=comment)
        ExpenseReport.objects.filter(pk=report.pk).update(
            approved_by=self.mgr_user, paid_date=date(2026, 11, 30), payment_reference="BP-1",
            rejection_reason="Wrong rate", ns_deleted_by="Jane")
        extras = {
            "comment": {"comment_id": reply.pk, "author_id": self.emp_user.pk},
            "mention": {"comment_id": comment.pk, "author_id": self.mgr_user.pk,
                        "mention_ids": [self.emp_user.pk]},
            "settlement_reminder": {"days": 40, "overdue": True},
        }
        for language in ("en", "id"):
            for user in (self.emp_user, self.mgr_user):
                set_user_language(user, language)
            for event in notifications.EVENTS:
                mail.outbox.clear()
                result = notifications.send(event, report.pk, extras.get(event))
                self.assertTrue(mail.outbox, f"{event} ({language}) sent nothing: {result}")
                message = mail.outbox[0]
                self.assertNotIn("{", message.subject, f"{event} ({language}) subject not filled in")
                html = message.alternatives[0][0] if message.alternatives else ""
                self.assertNotIn("{{", message.body + html, f"{event} ({language}) has a template left in it")
                if language == "id" and event in ("approved", "submitted", "paid"):
                    self.assertIn("laporan", message.body.lower(), f"{event} not in Indonesian")
