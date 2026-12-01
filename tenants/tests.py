"""
Multi-account behaviour: isolation between accounts, e-mail login, NetSuite-style
role switching, per-account NetSuite connections, jobs and the platform pages.
"""
from datetime import date
from decimal import Decimal
from io import StringIO

from django.contrib.auth import authenticate, get_user_model
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from expenses.models import ApprovalGroup, ApprovalRule, ExpenseCategory, ExpenseReport, IntegrationLog
from netsuite.client import MockNetSuiteClient
from netsuite.sync import pull_reference_data, push_expense_report

from . import jobs, roles
from .context import NoActiveTenant, _current, no_tenant, tenant_context
from .models import Membership, NetSuiteConnection, Tenant, TenantRole
from .testing import TenantTestCase, grant, switch

User = get_user_model()
TOKEN_A, TOKEN_B = "token-for-account-a-0123456789", "token-for-account-b-0123456789"


class TwoAccounts(TenantTestCase):
    """Account A (the test account) and account B, each with its own NetSuite data and people."""

    tenant_name, tenant_slug = "Alpha", "alpha"

    def setUp(self):
        self.a = self.tenant
        pull_reference_data(client=MockNetSuiteClient())
        self.alice = User.objects.create_user("alice@a.example", "alice@a.example", "pw")   # member of A
        self.b = self.other_account("Beta", "beta")
        with tenant_context(self.b):
            pull_reference_data(client=MockNetSuiteClient())
            self.bob = User.objects.create_user("bob@b.example", "bob@b.example", "pw")      # member of B
            self.b_report = self.report()
        self.a_report = self.report()

    def report(self):
        from expenses.models import Currency, Employee
        emp = Employee.objects.order_by("pk").first()
        report = ExpenseReport.objects.create(employee=emp, purpose="Trip", tran_date=date(2026, 11, 20))
        report.lines.create(category=ExpenseCategory.objects.get(name="Meals"), amount=Decimal("10"),
                            currency=Currency.objects.get(symbol="USD"))
        return report


class IsolationTests(TwoAccounts):
    def test_each_account_sees_only_its_rows(self):
        self.assertEqual(list(ExpenseReport.objects.all()), [self.a_report])
        with tenant_context(self.b):
            self.assertEqual(list(ExpenseReport.objects.all()), [self.b_report])
            self.assertEqual(ExpenseReport.objects.filter(pk=self.a_report.pk).count(), 0)
        # the same NetSuite IDs exist in both accounts, as separate rows
        self.assertEqual(ExpenseCategory.all_tenants.filter(ns_id="3").count(), 2)

    def test_related_rows_follow_the_account(self):
        self.assertEqual(self.a_report.lines.count(), 1)
        with tenant_context(self.b):
            from expenses.models import ExpenseLine
            self.assertFalse(ExpenseLine.objects.filter(report=self.a_report).exists())

    def test_no_account_no_data(self):
        with no_tenant():
            with self.assertRaises(NoActiveTenant):
                list(ExpenseReport.objects.all())
            with self.assertRaises(NoActiveTenant):
                ExpenseReport.objects.create(employee=self.a_report.employee, purpose="x")

    def test_querysets_built_without_account_take_the_active_one(self):
        with no_tenant():
            pending = ExpenseCategory.objects.filter(is_active=True)      # e.g. a form field at import time
        with tenant_context(self.b):
            self.assertTrue(all(c.tenant_id == self.b.pk for c in pending.all()))
        self.assertTrue(all(c.tenant_id == self.a.pk for c in pending.all()))
        with self.assertRaises(RuntimeError):
            list(pending)                                                  # never run the shared object itself

    def test_web_pages_never_show_another_accounts_records(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(reverse("expenses:report_detail", args=[self.b_report.pk])).status_code,
                         404)
        admin = User.objects.create_superuser("root", "root@example.com", "pw")
        self.client.force_login(admin)
        switch(self.client, self.a)
        with tenant_context(self.b):
            b_group = ApprovalGroup.finance()
        url = reverse("expenses:setup_edit", args=["approval-groups", b_group.pk])
        self.assertEqual(self.client.get(url).status_code, 404)
        users = self.client.get(reverse("expenses:setup_list", args=["users"])).content.decode()
        self.assertIn("alice@a.example", users)
        self.assertNotIn("bob@b.example", users)

    def test_pickers_only_offer_this_accounts_people(self):
        from expenses.setup import ApprovalGroupForm
        members = ApprovalGroupForm().fields["members"].queryset
        self.assertIn(self.alice, members)
        self.assertNotIn(self.bob, members)

    def test_api_user_cannot_reach_other_account(self):
        api = APIClient()
        api.force_authenticate(self.alice)
        self.assertEqual(api.get(f"/api/v1/reports/{self.b_report.pk}/").status_code, 404)
        resp = api.get("/api/v1/me/", HTTP_X_ROLE=f"{self.b.pk}:employee")   # not her account
        self.assertEqual(resp.status_code, 403)

    def test_linking_employees_ignores_other_accounts_logins(self):
        from expenses.models import Employee
        from netsuite.sync import link_users_to_employees
        with tenant_context(self.b):
            User.objects.create_user("sneaky", "manager@example.com", "pw")   # e-mail of an employee in A
        Employee.objects.filter(email__iexact="manager@example.com").update(user=None)
        link_users_to_employees()
        self.assertFalse(Employee.objects.filter(user__username="sneaky").exists())


class InboundKeyTests(TwoAccounts):
    def setUp(self):
        super().setUp()
        self.set_netsuite(inbound_token=TOKEN_A)
        with tenant_context(self.b):
            conn = self.b.netsuite
            from .models import hash_token
            conn.inbound_token_hash = hash_token(TOKEN_B)
            conn.save()
        for report, account in ((self.a_report, self.a), (self.b_report, self.b)):
            with tenant_context(account):
                ExpenseReport.objects.filter(pk=report.pk).update(status="approved", ns_internal_id="777")

    def post(self, token):
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Api-Key {token}")
        return api.post("/api/v1/netsuite/expense-report-status/",
                        {"ns_internal_id": "777", "status": "paid", "paid_date": "2026-12-01"}, format="json")

    def test_key_selects_the_account(self):
        self.assertEqual(self.post(TOKEN_B).status_code, 200)        # same NetSuite ID in both accounts
        self.a_report.refresh_from_db()
        self.b_report.refresh_from_db()
        self.assertEqual((self.a_report.status, self.b_report.status), ("approved", "paid"))
        with tenant_context(self.b):
            self.assertTrue(IntegrationLog.objects.filter(direction="inbound", success=True).exists())
        self.assertFalse(IntegrationLog.objects.filter(direction="inbound").exists())

    def test_inactive_account_key_refused(self):
        Tenant.objects.filter(pk=self.b.pk).update(is_active=False)
        self.assertEqual(self.post(TOKEN_B).status_code, 401)

    def test_new_key_replaces_old_and_only_hash_is_stored(self):
        conn = self.a.netsuite
        token = conn.new_inbound_token()
        self.assertNotIn(token, str(NetSuiteConnection.objects.filter(pk=conn.pk).values().first()))
        self.assertEqual(self.post(TOKEN_A).status_code, 401)
        self.assertEqual(self.post(token).status_code, 200)


class EmailLoginTests(TenantTestCase):
    def test_login_by_email_case_insensitive(self):
        user = User.objects.create_user("x", "Person@Example.com", "pw-12345")
        self.assertEqual(authenticate(username="person@example.COM", password="pw-12345"), user)
        self.assertIsNone(authenticate(username="person@example.com", password="wrong"))
        self.assertEqual(authenticate(username="x", password="pw-12345"), user)     # break-glass by username

    def test_email_unique(self):
        User.objects.create_user("one", "same@example.com", "pw")
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.create_user("two", "SAME@example.com", "pw")

    def test_web_login_form(self):
        User.objects.create_user("y", "web@example.com", "pw-12345")
        resp = self.client.post("/accounts/login/", {"username": "WEB@example.com", "password": "pw-12345"})
        self.assertEqual(resp.status_code, 302)

    def test_no_account_access(self):
        with no_tenant():
            loner = User.objects.create_user("loner", "loner@example.com", "pw")
        self.client.force_login(loner)
        self.assertRedirects(self.client.get("/"), reverse("tenants:no_access"), target_status_code=403)


class RoleSwitchTests(TwoAccounts):
    def setUp(self):
        super().setUp()
        self.finance = TenantRole.objects.create(name="Finance", restriction="none")
        self.finance.permissions.add(*__import__("django.contrib.auth.models", fromlist=["Permission"]).Permission
                                     .objects.filter(codename__in=["sync_expensereport", "view_approvalrule"]))
        self.clerk = TenantRole.objects.create(name="Clerk")
        m = Membership.objects.get(user=self.alice)
        m.roles.add(self.finance, self.clerk)
        Membership.all_tenants.create(tenant=self.b, user=self.alice, is_admin=True)

    def test_choices_like_netsuite(self):
        self.assertEqual([(c.tenant.slug, c.role_name) for c in roles.choices_for(self.alice)],
                         [("alpha", "Clerk"), ("alpha", "Finance"), ("beta", "Administrator")])

    def test_permissions_follow_the_active_role(self):
        self.client.force_login(self.alice)
        switch(self.client, self.a, str(self.clerk.pk))
        self.assertEqual(self.client.get(reverse("expenses:approval_rules")).status_code, 403)
        switch(self.client, self.a, str(self.finance.pk))
        self.assertEqual(self.client.get(reverse("expenses:approval_rules")).status_code, 200)
        switch(self.client, self.b, "admin")
        page = self.client.get(reverse("expenses:setup_list", args=["users"]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "bob@b.example")

    def test_forged_choice_is_ignored(self):
        self.client.force_login(self.alice)
        switch(self.client, self.a, str(self.clerk.pk))
        resp = self.client.post("/switch-role/", {"choice": f"{self.a.pk}:admin"})   # not an admin there
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.client.get(reverse("expenses:approval_rules")).status_code, 403)

    def test_last_role_is_remembered(self):
        self.client.force_login(self.alice)
        switch(self.client, self.b, "admin")
        self.assertEqual(roles.default_choice(self.alice).key, f"{self.b.pk}:admin")

    def test_api_x_role(self):
        api = APIClient()
        api.force_authenticate(self.alice)
        me = api.get("/api/v1/me/", HTTP_X_ROLE=f"{self.b.pk}:admin").data
        self.assertEqual((me["account"]["slug"], me["role"]["name"]), ("beta", "Administrator"))
        self.assertEqual(len(me["roles"]), 3)
        # as B's administrator she sees B's reports; as a clerk in A she does not
        self.assertEqual(api.get(f"/api/v1/reports/{self.b_report.pk}/", HTTP_X_ROLE=f"{self.b.pk}:admin")
                         .status_code, 200)
        self.assertEqual(api.get(f"/api/v1/reports/{self.b_report.pk}/", HTTP_X_ROLE=f"{self.a.pk}:{self.clerk.pk}")
                         .status_code, 404)

    def test_other_peoples_permissions_use_all_their_roles(self):
        # During Alice's request in the Clerk role, Bob-like checks of others are unaffected
        from .context import activate_role
        token = activate_role(self.alice, str(self.clerk.pk))
        try:
            self.assertFalse(self.alice.has_perm("expenses.sync_expensereport"))
            other = User.objects.create_user("carol@a.example", "carol@a.example", "pw")
            Membership.objects.get(user=other).roles.add(self.finance)
            self.assertTrue(User.objects.get(pk=other.pk).has_perm("expenses.sync_expensereport"))
        finally:
            from .context import _role
            _role.reset(token)


def count_reports():
    return list(ExpenseReport.objects.values_list("pk", flat=True))


class JobTests(TwoAccounts):
    def test_queued_job_runs_for_its_account(self):
        self.assertEqual(jobs.run_in_tenant(self.b.pk, "tenants.tests.count_reports"), [self.b_report.pk])
        self.assertEqual(jobs.run_in_tenant(self.a.pk, "tenants.tests.count_reports"), [self.a_report.pk])
        Tenant.objects.filter(pk=self.b.pk).update(is_active=False)
        self.assertIn("skipped", jobs.run_in_tenant(self.b.pk, "tenants.tests.count_reports"))

    def test_scheduled_job_runs_for_every_account(self):
        from expenses.tasks import send_approval_reminders
        with no_tenant():
            summary = send_approval_reminders()
        self.assertIn("alpha:", summary)
        self.assertIn("beta:", summary)

    def test_push_uses_the_accounts_connection(self):
        with tenant_context(self.b):
            NetSuiteConnection.objects.filter(tenant=self.b).update(external_id_prefix="BETA-")
            self.b.refresh_from_db()
            del self.b._netsuite_cache
            report = ExpenseReport.objects.get(pk=self.b_report.pk)
            ExpenseReport.objects.filter(pk=report.pk).update(status="approved")
            report.refresh_from_db()
            client = MockNetSuiteClient()
            push_expense_report(report, client=client)
            self.assertTrue(report.netsuite_external_id.startswith("BETA-"))


class ConnectionPageTests(TenantTestCase):
    def setUp(self):
        self.admin = User.objects.create_user("adm@example.com", "adm@example.com", "pw")
        Membership.objects.filter(user=self.admin).update(is_admin=True)
        self.client.force_login(self.admin)
        self.url = reverse("expenses:netsuite_connection")

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.PEM = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()).decode()
        cls.KEY_BODY = cls.PEM.splitlines()[1]          # a line of the secret that must never show up

    def test_secrets_encrypted_and_write_only(self):
        resp = self.client.post(self.url, {
            "action": "save", "auth_mode": "oauth2", "account_id": "1234567_SB1", "client_id": "cid",
            "certificate_id": "cert", "private_key": self.PEM, "jwt_algorithm": "PS256",
            "sync_on_approve": "on", "external_id_prefix": "EXPPORTAL-", "timeout": "60"})
        self.assertEqual(resp.status_code, 302, resp.content[:500])
        with connection.cursor() as cursor:
            cursor.execute("SELECT private_key FROM tenants_netsuiteconnection WHERE tenant_id = %s", [self.tenant.pk])
            raw = cursor.fetchone()[0]
        self.assertTrue(raw.startswith("enc:"))
        self.assertNotIn(self.KEY_BODY, raw)
        conn = NetSuiteConnection.objects.get(tenant=self.tenant)
        self.assertEqual(conn.private_key, self.PEM)
        page = self.client.get(self.url).content.decode()
        self.assertNotIn(self.KEY_BODY, page)                         # never shown again
        # saving without re-entering the key keeps it
        self.client.post(self.url, {
            "action": "save", "auth_mode": "oauth2", "account_id": "1234567_SB1", "client_id": "cid2",
            "certificate_id": "cert", "private_key": "", "jwt_algorithm": "PS256", "external_id_prefix": "X-",
            "timeout": "60"})
        conn.refresh_from_db()
        self.assertEqual((conn.client_id, conn.private_key), ("cid2", self.PEM))

    def test_certificate_instead_of_key_is_refused(self):
        resp = self.client.post(self.url, {
            "action": "save", "auth_mode": "oauth2", "account_id": "1", "client_id": "c", "certificate_id": "c",
            "private_key": "-----BEGIN CERTIFICATE-----\nabc\n-----END CERTIFICATE-----", "jwt_algorithm": "PS256",
            "external_id_prefix": "X-", "timeout": "60"})
        self.assertContains(resp, "not the certificate")

    def test_test_button_in_demo_mode(self):
        resp = self.client.post(self.url, {"action": "test"}, follow=True)
        self.assertContains(resp, "Connected")

    def test_inbound_key_shown_once(self):
        resp = self.client.post(self.url, {"action": "new_key"})
        token = resp.context["new_token"]
        self.assertTrue(token)
        self.assertNotIn(token, self.client.get(self.url).content.decode())

    def test_employee_has_no_access(self):
        plain = User.objects.create_user("plain@example.com", "plain@example.com", "pw")
        self.client.force_login(plain)
        self.assertEqual(self.client.get(self.url).status_code, 403)


class PlatformTests(TestCase):
    """Accounts are managed by the system owner (superusers) in the Django admin only."""

    def test_create_account_in_django_admin_and_command(self):
        owner = User.objects.create_superuser("owner", "owner@example.com", "pw")
        self.client.force_login(owner)
        resp = self.client.post(reverse("admin:tenants_tenant_add"), {
            "name": "Gamma Ltd", "slug": "gamma", "time_zone": "Asia/Jakarta", "is_active": "on",
            "admin_email": "boss@gamma.example", "admin_password": "Long-pass-123"})
        self.assertEqual(resp.status_code, 302, resp.content[:800])
        gamma = Tenant.objects.get(slug="gamma")
        boss = User.objects.get(email="boss@gamma.example")
        self.assertTrue(boss.check_password("Long-pass-123"))
        self.assertTrue(Membership.all_tenants.get(tenant=gamma, user=boss).is_admin)
        with tenant_context(gamma):
            self.assertIsNotNone(ApprovalGroup.finance())        # every account starts with a Finance group
        self.assertEqual(gamma.netsuite.auth_mode, "mock")
        self.assertFalse(TenantAdminCheck.can_delete(owner, gamma))   # deactivate instead
        call_command("create_account", "Delta", "--admin-email", "boss@gamma.example", stdout=StringIO())
        self.assertEqual(len(roles.choices_for(boss)), 2)          # one login, two accounts

    def test_no_account_pages_in_the_portal(self):
        account = Tenant.objects.create(name="Eps", slug="eps")
        admin = User.objects.create_user("a@eps.example", "a@eps.example", "pw", is_staff=True)
        Membership.all_tenants.create(tenant=account, user=admin, is_admin=True)
        self.client.force_login(admin)
        self.assertEqual(self.client.get("/setup/accounts/").status_code, 404)
        self.assertNotIn("Platform", [g["label"] for g in self.client.get("/").context["menu"]])
        self.assertNotEqual(self.client.get(reverse("admin:tenants_tenant_changelist")).status_code, 200)
        owner = User.objects.create_superuser("owner", "owner@example.com", "pw")
        self.client.force_login(owner)
        self.assertNotIn("Platform", [g["label"] for g in self.client.get("/").context["menu"]])


class TenantAdminCheck:
    @staticmethod
    def can_delete(user, account):
        from django.contrib import admin as django_admin
        from django.test import RequestFactory
        request = RequestFactory().get("/")
        request.user = user
        return django_admin.site._registry[Tenant].has_delete_permission(request, account)


class MigrationTests(TestCase):
    """The first-account migration's helpers, on the current schema."""

    def test_rules_and_reports_need_a_account(self):
        token = _current.set(None)
        try:
            with self.assertRaises(NoActiveTenant):
                ApprovalRule.objects.create(name="x")
        finally:
            _current.reset(token)


class AccountDisplayAndTimeZoneTests(TwoAccounts):
    def test_admin_shows_the_account_read_only(self):
        from expenses.models import Subsidiary
        root = User.objects.create_superuser("root", "root@example.com", "pw")
        self.client.force_login(root)
        switch(self.client, self.a)
        sub = Subsidiary.objects.get(name="Parent Company")
        page = self.client.get(reverse("admin:expenses_subsidiary_change", args=[sub.pk]))
        self.assertContains(page, "Account:")
        self.assertContains(page, "Alpha")
        self.assertNotContains(page, 'name="tenant"')                 # cannot be changed
        listing = self.client.get(reverse("admin:expenses_subsidiary_changelist"))
        self.assertContains(listing, "column-tenant")

    def test_time_zone_follows_the_account(self):
        from django.utils import timezone
        Tenant.objects.filter(pk=self.b.pk).update(time_zone="Asia/Jakarta")
        self.b.refresh_from_db()
        with tenant_context(self.b):
            self.assertEqual(str(timezone.get_current_timezone()), "Asia/Jakarta")
        self.assertNotEqual(str(timezone.get_current_timezone()), "Asia/Jakarta")
        Membership.all_tenants.create(tenant=self.b, user=self.alice)
        self.client.force_login(self.alice)
        switch(self.client, self.b, "employee")
        from unittest import mock

        from .context import activate_time_zone
        with mock.patch("tenants.middleware.activate_time_zone", wraps=activate_time_zone) as used:
            self.client.get("/")
        self.assertIn(mock.call(self.b), used.call_args_list)           # the request ran in Jakarta time


class HeaderAndAccountSettingsTests(TwoAccounts):
    def png(self):
        import io

        from django.core.files.uploadedfile import SimpleUploadedFile
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (900, 300), (255, 0, 0)).save(buf, format="PNG")
        return SimpleUploadedFile("logo.png", buf.getvalue(), content_type="image/png")

    def test_admin_uploads_logo_and_time_zone(self):
        Membership.objects.filter(user=self.alice).update(is_admin=True)
        self.client.force_login(self.alice)
        switch(self.client, self.a)
        url = reverse("tenants:account_settings")
        resp = self.client.post(url, {"name": "Alpha Group", "time_zone": "Asia/Jakarta", "logo_upload": self.png()})
        self.assertEqual(resp.status_code, 302, resp.content[:500])
        self.a.refresh_from_db()
        self.assertEqual((self.a.name, self.a.time_zone), ("Alpha Group", "Asia/Jakarta"))
        self.assertTrue(self.a.logo.startswith("data:image/png;base64,"))
        page = self.client.get("/").content.decode()
        self.assertIn(self.a.logo, page)                                # next to the application logo
        self.assertIn("Alpha Group", page)
        bad = self.client.post(url, {"name": "Alpha Group", "logo_upload": __import__(
            "django.core.files.uploadedfile", fromlist=["x"]).SimpleUploadedFile("x.png", b"not an image")})
        self.assertEqual(bad.status_code, 200)                         # refused

    def test_only_account_admins(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(reverse("tenants:account_settings")).status_code, 403)

    def test_user_menu_lists_roles_and_other_accounts(self):
        Membership.all_tenants.create(tenant=self.b, user=self.alice, is_admin=True)
        self.client.force_login(self.alice)
        switch(self.client, self.a, "employee")
        menu = self.client.get("/").context["account_menu"]
        self.assertEqual([c.role_name for c in menu["roles"]], ["Employee"])
        self.assertEqual([(o["tenant"].slug, o["badge"]) for o in menu["others"]], [("beta", "Demo")])
        page = self.client.get("/").content.decode()
        self.assertIn("Log out", page)
        self.assertIn("Switch to another account", page)
        # choosing an account in the menu opens it in its default role
        self.client.post(reverse("tenants:switch_role"), {"choice": menu["others"][0]["key"]})
        self.assertEqual(self.client.get("/").context["tenant"], self.b)

    def test_sandbox_badge(self):
        NetSuiteConnection.objects.filter(tenant=self.b).update(auth_mode="oauth2", account_id="1234567_SB1")
        self.assertEqual(Tenant.objects.get(pk=self.b.pk).badge, "SB")
