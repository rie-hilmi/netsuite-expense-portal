"""Cash advance controls: open advance limits, settlement deadline, reminders, Setup page."""
from datetime import timedelta

from django.core import mail
from django.urls import reverse
from django.utils import timezone

from . import policy
from .advances import send_settlement_reminders
from .models import AdvancePolicy, ExpenseReport, ExpenseTransactionType
from .tests import BaseCase, User


class AdvanceBase(BaseCase):
    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()
        self.ca = ExpenseTransactionType.objects.get(kind="cash_advance")
        self.policy = AdvancePolicy.current()

    def advance(self, status="paid", paid_days=10, **kw):
        r = self.make_report(transaction_type=self.ca, **kw)
        ExpenseReport.objects.filter(pk=r.pk).update(
            status=status, paid_date=self.today - timedelta(days=paid_days) if status == "paid" else None)
        r.refresh_from_db()
        return r

    def configure(self, **fields):
        for k, v in fields.items():
            setattr(self.policy, k, v)
        self.policy.save()

    def messages(self, report):
        result = policy.check(report)
        return result.errors, result.warnings


class LimitTests(AdvanceBase):
    def test_off_by_default(self):
        self.advance()
        self.advance()
        draft = self.advance(status="draft")
        errors, warnings = self.messages(draft)
        self.assertFalse([m for m in errors + warnings if "Cash Advance" in m])

    def test_maximum_open_advances_blocks_a_new_one(self):
        self.configure(max_open=2)
        self.advance()
        self.advance(status="approved")
        draft = self.advance(status="draft")
        errors, _ = self.messages(draft)
        self.assertTrue(any("already has 2 open Cash Advances" in e and "the maximum is 2" in e for e in errors))
        self.configure(blocking=False)
        errors, warnings = self.messages(draft)
        self.assertFalse(any("open Cash Advances" in e for e in errors))
        self.assertTrue(any("open Cash Advances" in w for w in warnings))

    def test_approvers_see_it_as_a_warning(self):
        self.configure(max_open=1)
        self.advance()
        pending = self.advance(status="pending_approval")
        errors, warnings = self.messages(pending)
        self.assertFalse(any("open Cash Advance" in e for e in errors))
        self.assertTrue(any("already has 1 open Cash Advance " in w for w in warnings))

    def test_settled_advances_do_not_count(self):
        self.configure(max_open=1)
        settled = self.advance()
        ExpenseReport.objects.create(employee=self.employee, purpose="st", is_settlement=True, settles=settled,
                                     transaction_type=self.ca, status="approved")
        errors, _ = self.messages(self.advance(status="draft"))
        self.assertFalse(any("open Cash Advance" in e for e in errors))

    def test_maximum_outstanding_amount_per_currency(self):
        self.configure(max_outstanding={"USD": "300"})                     # each advance is 155.00 USD
        self.advance()
        errors, _ = self.messages(self.advance(status="draft"))
        self.assertTrue(any("would total 310.00 USD, over the maximum of 300.00 USD" in e for e in errors))
        self.configure(max_outstanding={"IDR": "1"})                       # other currencies: no limit here
        errors, _ = self.messages(self.advance(status="draft"))
        self.assertFalse(any("would total" in e for e in errors))

    def test_overdue_advance_blocks_a_new_one(self):
        self.configure(settle_within_days=30)
        old = self.advance(paid_days=40)
        self.advance(paid_days=5)
        errors, _ = self.messages(self.advance(status="draft"))
        self.assertEqual([e for e in errors if "not settled" in e],
                         [f"{old.reference} was paid 40 days ago and is not settled yet (settle within 30 days)."])

    def test_submit_is_refused(self):
        from django.core.exceptions import ValidationError

        from . import services

        self.configure(max_open=1)
        self.advance()
        draft = self.advance(status="draft")
        with self.assertRaises(ValidationError):
            services.submit(draft, self.emp_user)


class ReminderTests(AdvanceBase):
    def test_reminders_at_each_threshold_last_one_to_the_supervisor(self):
        self.configure(reminder_days="30, 60")
        advance = self.advance(paid_days=35)
        self.advance(paid_days=10)                                          # too recent
        mail.outbox.clear()
        self.assertEqual(send_settlement_reminders(), 1)
        self.assertEqual(mail.outbox[-1].to, ["employee@example.com"])
        self.assertIn("Please settle your Cash Advance", mail.outbox[-1].subject)
        self.assertEqual(send_settlement_reminders(), 0)                    # once per threshold
        ExpenseReport.objects.filter(pk=advance.pk).update(paid_date=self.today - timedelta(days=65))
        self.assertEqual(send_settlement_reminders(), 1)
        self.assertEqual(mail.outbox[-1].to, ["employee@example.com", "manager@example.com"])

    def test_no_reminder_once_the_settlement_is_handed_in(self):
        self.configure(reminder_days="30")
        advance = self.advance(paid_days=35)
        ExpenseReport.objects.create(employee=self.employee, purpose="st", is_settlement=True, settles=advance,
                                     transaction_type=self.ca, status="pending_approval")
        self.assertEqual(send_settlement_reminders(), 0)


class SetupPageTests(AdvanceBase):
    def test_admin_sets_the_policy(self):
        admin = User.objects.create_superuser("root", "root@example.com", "pw")
        self.client.force_login(admin)
        listing = self.client.get(reverse("expenses:setup_list", args=["cash-advance-policy"]))
        self.assertContains(listing, "No limit")
        url = reverse("expenses:setup_edit", args=["cash-advance-policy", self.policy.pk])
        page = self.client.get(url)
        self.assertContains(page, "Maximum outstanding (USD)")
        resp = self.client.post(url, {"max_open": "3", "settle_within_days": "30", "blocking": "on",
                                      "reminder_days": "90;30, 60", "max_outstanding_USD": "2500"})
        self.assertEqual(resp.status_code, 302)
        self.policy.refresh_from_db()
        self.assertEqual((self.policy.max_open, self.policy.reminder_days, self.policy.max_outstanding),
                         (3, "30, 60, 90", {"USD": "2500"}))
        resp = self.client.post(url, {"reminder_days": "soon"})
        self.assertContains(resp, "Enter whole numbers of days")
