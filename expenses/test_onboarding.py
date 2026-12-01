"""Getting started: detected steps, inviting employees, setting a password, forgot password."""
import re

from django.core import mail
from django.urls import reverse

from tenants.models import Membership

from . import onboarding
from .models import ApprovalGroup, Employee
from .tests import BaseCase, User


class StepTests(BaseCase):
    def test_steps_are_detected(self):
        steps = {s.key: s for s in onboarding.steps(self.tenant)}
        self.assertFalse(steps["netsuite"].done)                     # demo mode
        self.assertIn("Demo mode", steps["netsuite"].status)
        self.assertTrue(steps["data"].done)                          # the mock data was pulled
        self.assertFalse(steps["finance"].done)
        ApprovalGroup.finance().members.add(self.mgr_user)
        self.assertTrue({s.key: s for s in onboarding.steps(self.tenant)}["finance"].done)
        self.assertEqual([s.key for s in onboarding.steps(self.tenant) if not s.required],
                         ["rules", "numbering", "policy", "security"])

    def test_page_for_administrators_only(self):
        self.client.force_login(self.mgr_user)
        self.assertEqual(self.client.get(reverse("expenses:getting_started")).status_code, 403)
        Membership.objects.filter(user=self.other_user).update(is_admin=True)
        self.client.force_login(self.other_user)
        page = self.client.get(reverse("expenses:getting_started"))
        self.assertContains(page, "Connect NetSuite")
        home = self.client.get(reverse("expenses:approval_list"))
        self.assertContains(home, "Finish setting up")                # the banner
        self.assertContains(home, "Getting started")                  # menu item with progress


class InvitationTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user("ada", "ada@example.com", "pw")
        Membership.objects.filter(user=self.admin).update(is_admin=True)
        self.client.force_login(self.admin)

    def test_invite_set_password_and_sign_in(self):
        rina = Employee.objects.get(email="staff@example.com")
        self.assertIsNone(rina.user)
        mail.outbox.clear()
        resp = self.client.post(reverse("expenses:getting_started"), {"action": "invite"}, follow=True)
        self.assertContains(resp, "new login(s) got an e-mail")
        rina.refresh_from_db()
        self.assertIsNotNone(rina.user)
        self.assertFalse(rina.user.has_usable_password())
        self.assertTrue(Membership.objects.filter(user=rina.user, is_active=True).exists())
        msg = next(m for m in mail.outbox if m.to == ["staff@example.com"])
        link = re.search(r"https?://\S+(/accounts/password/\S+/)", msg.body).group(1)
        self.client.logout()
        resp = self.client.post(link, {"new_password1": "Short", "new_password2": "Short"})
        self.assertContains(resp, "at least 8 characters")
        resp = self.client.post(link, {"new_password1": "Rina-new-pass-2", "new_password2": "Rina-new-pass-2"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(int(self.client.session["_auth_user_id"]), rina.user_id)
        self.assertEqual(self.client.get(link).status_code, 410)               # used once

    def test_existing_login_from_another_account_joins(self):
        existing = User.objects.create_user("rina-elsewhere", "staff@example.com", "pw")
        Membership.objects.filter(user=existing).delete()
        mail.outbox.clear()
        result = onboarding.invite_employees(self.admin)
        self.assertEqual(result["joined"], 1)
        self.assertEqual(Employee.objects.get(email="staff@example.com").user, existing)
        self.assertIn("already have a login", next(m for m in mail.outbox if m.to == ["staff@example.com"]).body)


class ForgotPasswordTests(BaseCase):
    def test_forgot_password(self):
        mail.outbox.clear()
        resp = self.client.post(reverse("forgot_password"), {"email": "employee@example.com"})
        self.assertContains(resp, "is on its way")
        self.assertEqual(mail.outbox[-1].to, ["employee@example.com"])
        resp = self.client.post(reverse("forgot_password"), {"email": "nobody@example.com"})
        self.assertContains(resp, "is on its way")                            # says nothing about the address
        self.assertEqual(len(mail.outbox), 1)
        self.assertContains(self.client.get(reverse("login")), "Forgot your password?")
