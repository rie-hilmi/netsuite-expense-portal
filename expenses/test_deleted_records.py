"""Setup → Deleted records, change sources, and the history added for roles, users and security settings."""
from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APIClient

from tenants.audit import reset_source, set_source
from tenants.models import Membership, SsoConfig, TenantRole
from tenants.testing import grant

from . import deleted_records
from .models import ApprovalRule, ApprovalRuleStep, ExpenseReport
from .tests import BaseCase

User = get_user_model()


class DeletedRecordsTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user("adm", "adm@example.com", "pw")
        Membership.objects.filter(user=self.admin).update(is_admin=True)

    def delete_draft_on_the_web(self):
        report = self.make_report()
        self.client.force_login(self.emp_user)
        self.client.post(reverse("expenses:select_employee"), {"employee": self.employee.pk})
        self.client.post(reverse("expenses:report_delete", args=[report.pk]))
        self.assertFalse(ExpenseReport.objects.filter(pk=report.pk).exists())
        return report

    def test_draft_with_its_lines(self):
        report = self.delete_draft_on_the_web()
        rows = deleted_records.deleted(self.tenant)
        self.assertEqual([r["label"] for r in rows], ["Expense report"])
        row = rows[0]
        self.assertEqual((row["id"], row["user"], row["source"]), (report.pk, self.emp_user, "Web"))
        self.assertEqual(len(row["parts"]), 2)                 # the two lines, under the report

    def test_line_removed_alone_is_its_own_row(self):
        report = self.make_report()
        report.lines.first().delete()
        rows = deleted_records.deleted(self.tenant)
        self.assertEqual([r["label"] for r in rows], ["Expense line"])

    def test_setup_record_and_filters(self):
        rule = ApprovalRule.objects.create(name="Old rule", priority=5)
        ApprovalRuleStep.objects.create(rule=rule, sequence=1, approver_type="supervisor")
        token = set_source("job")
        try:
            rule.delete()
        finally:
            reset_source(token)
        self.delete_draft_on_the_web()
        rows = deleted_records.name_rows(deleted_records.deleted(self.tenant, kind="approvalrule"))
        self.assertEqual([(r["name"], r["source"], len(r["parts"])) for r in rows],
                         [("5. Old rule", "Background job", 1)])
        self.assertEqual(len(deleted_records.deleted(self.tenant, user_id=self.emp_user.pk)), 1)

    def test_other_accounts_records_are_not_shown(self):
        from tenants.context import tenant_context
        from tenants.models import Tenant

        other = Tenant.objects.create(name="Other", slug="other")
        with tenant_context(other):
            ApprovalRule.objects.create(name="Theirs", priority=1).delete()
        self.assertEqual(deleted_records.deleted(self.tenant), [])

    def test_pages_and_permission(self):
        report = self.delete_draft_on_the_web()
        self.client.force_login(self.other_user)        # no permission yet
        self.assertEqual(self.client.get(reverse("expenses:deleted_records")).status_code, 403)
        auditor = grant(self.other_user, "view_deletedrecord")
        self.client.force_login(auditor)
        r = self.client.get(reverse("expenses:deleted_records"))
        self.assertContains(r, "Expense report")
        self.assertContains(r, "Deleted records")                # menu item
        history_id = ExpenseReport.history.get(id=report.pk, history_type="-").history_id
        r = self.client.get(reverse("expenses:deleted_record", args=["expensereport", history_id]))
        self.assertContains(r, "Values when deleted")
        self.assertContains(r, "Client visit")
        self.assertContains(r, "Deleted with it (2)")
        csv = self.client.get(reverse("expenses:deleted_records"), {"format": "csv"})
        self.assertIn("Expense report", csv.content.decode())
        self.assertEqual(self.client.get(reverse("expenses:deleted_record", args=["nope", 1])).status_code, 404)

    def test_api_changes_marked(self):
        api = APIClient()
        api.force_authenticate(self.emp_user)
        report = self.make_report()
        r = api.delete(f"/api/v1/reports/{report.pk}/")
        self.assertEqual(r.status_code, 204, r.content)
        self.assertEqual(ExpenseReport.history.get(id=report.pk, history_type="-").history_source, "api")


class NewHistoryTests(BaseCase):
    def test_roles_users_and_security_settings_are_audited(self):
        role = TenantRole.objects.create(name="Auditors")
        member = Membership.objects.get(user=self.other_user)
        member.roles.add(role)
        member.is_admin = True
        member.save()
        self.assertTrue(Membership.history.filter(id=member.pk, is_admin=True).exists())
        role_id = role.pk
        role.delete()
        self.assertTrue(TenantRole.history.filter(id=role_id, history_type="-").exists())
        sso = SsoConfig.objects.create(issuer="https://idp.example.com", client_id="x", client_secret="top-secret")
        record = SsoConfig.history.get(id=sso.pk)
        self.assertFalse(hasattr(record, "client_secret"))     # secrets are never copied into the history
        self.tenant.require_two_factor = True
        self.tenant.save()
        self.assertTrue(type(self.tenant).history.filter(id=self.tenant.pk, require_two_factor=True).exists())
        self.assertFalse(hasattr(type(self.tenant).history.first(), "logo"))
