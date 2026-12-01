"""Reports never end up without an approver, and a bad NetSuite key never breaks an approval."""
from unittest import mock

from tenants.models import Membership

from . import routing, services
from .models import ApprovalGroup, ApprovalRule, ApprovalRuleStep, ExpenseReport
from .org import get_chart
from .tests import BaseCase, User


class NoApproverLeftTests(BaseCase):
    """The only possible approvers entered the report themselves, as expense delegates."""

    def test_group_step_falls_back_to_the_supervisor(self):
        # Eve is the only member of the approving group and of Finance, and enters Sam's report.
        group = ApprovalGroup.objects.create(name="Controllers")
        group.members.add(self.other_user)
        ApprovalGroup.finance().members.add(self.other_user)
        rule = ApprovalRule.objects.create(name="Controllers only", priority=1)
        ApprovalRuleStep.objects.create(rule=rule, approver_type="group", group=group)
        self.employee.expense_delegates.add(self.other_user)
        report = self.make_report(entered_by=self.other_user)
        services.submit(report, self.other_user)

        self.assertFalse(services.can_approve(self.other_user, report))          # she entered it
        self.assertEqual(services.approval_role(self.mgr_user, report), "Escalated: nobody else can approve")
        self.assertIn(report, services.reports_awaiting(self.mgr_user))
        self.assertEqual(services.pending_with(report), [get_chart().name(self.mgr_user)])
        services.approve(report, self.mgr_user)
        report.refresh_from_db()
        self.assertEqual(report.status, "approved")

    def test_account_administrator_is_the_last_resort(self):
        # Alex (Sam's supervisor, top of the chain) enters Sam's report; Finance has no members.
        self.employee.expense_delegates.add(self.mgr_user)
        admin = User.objects.create_user("ada", "ada@example.com", "pw")
        Membership.objects.filter(user=admin).update(is_admin=True)
        report = self.make_report(entered_by=self.mgr_user)
        services.submit(report, self.mgr_user)

        fallback = routing.default_approvers(report, get_chart())
        self.assertEqual((fallback.kind, fallback.ids), ("admin", [admin.pk]))
        self.assertFalse(services.can_approve(self.mgr_user, report))
        self.assertEqual(services.approval_role(admin, report), "Account administrator: nobody else can approve")
        self.assertIn(report, services.reports_awaiting(admin))
        self.assertEqual([u.pk for u in services.approval_recipients(report)], [admin.pk])   # gets the e-mail
        services.approve(report, admin)
        report.refresh_from_db()
        self.assertEqual(report.status, "approved")

    def test_normal_routing_is_unchanged(self):
        report = self.make_report()
        services.submit(report, self.emp_user)
        fallback = routing.default_approvers(report, get_chart())
        self.assertEqual((fallback.kind, fallback.ids), ("supervisor", [self.mgr_user.pk]))
        self.assertEqual(services.approval_role(self.mgr_user, report), "Direct supervisor")


BAD_KEY = "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----"


class BadPrivateKeyTests(BaseCase):
    def test_connection_form_refuses_a_key_that_cannot_be_read(self):
        from .setup import ConnectionForm

        form = ConnectionForm({"auth_mode": "oauth2", "account_id": "TEST123", "client_id": "x",
                               "certificate_id": "x", "private_key": BAD_KEY, "jwt_algorithm": "PS256",
                               "external_id_prefix": "EXPPORTAL-", "timeout": 60}, instance=self.tenant.netsuite)
        self.assertFalse(form.is_valid())
        self.assertIn("This private key cannot be read", str(form.errors["private_key"]))

    def test_signing_error_is_a_netsuite_sign_in_error(self):
        from netsuite.auth import OAuth2ClientCredentials
        from netsuite.exceptions import NetSuiteAuthError

        auth = OAuth2ClientCredentials("TEST123", "x", "x", private_key=BAD_KEY)
        with self.assertRaisesMessage(NetSuiteAuthError, "cannot be used to sign in"):
            auth._client_assertion()

    def test_approval_never_breaks_when_posting_fails_unexpectedly(self):
        report = self.make_report()
        services.submit(report, self.emp_user)
        with mock.patch("netsuite.sync.push_expense_report", side_effect=RuntimeError("boom")):
            services.approve(report, self.mgr_user)                     # no exception for the approver
        report.refresh_from_db()
        self.assertEqual((report.status, report.sync_status), ("approved", ExpenseReport.SyncStatus.FAILED))
        self.assertIn("boom", report.last_sync_error)
