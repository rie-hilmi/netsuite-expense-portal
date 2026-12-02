"""Account data export and permanent deletion (tenants/lifecycle.py)."""
import csv
import io
import os
import shutil
import tempfile
import zipfile
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from netsuite import client as ns_client

from . import lifecycle
from .context import tenant_context
from .models import AccountExport, Membership, Tenant

User = get_user_model()


MEDIA = tempfile.mkdtemp()


@override_settings(MEDIA_ROOT=MEDIA)
class LifecycleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        ns_client.reset_clients()
        call_command("load_demo_data", samples=15, stdout=StringIO())
        cls.demo = Tenant.objects.get(slug="demo")
        cls.second = Tenant.objects.get(slug="second")
        from expenses.models import ExpenseReport

        with tenant_context(cls.demo):
            cls.report = ExpenseReport.objects.filter(lines__isnull=False).first()
            line = cls.report.lines.first()
            line.receipt.save("taxi.pdf", ContentFile(b"%PDF-1.4 receipt"), save=True)
            cls.receipt_name = line.receipt.name
            cls.line_pk = line.pk

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        from django.core.files.storage import default_storage

        if not default_storage.exists(self.receipt_name):      # a deletion test removed it
            default_storage.save(self.receipt_name, ContentFile(b"%PDF-1.4 receipt"))

    def counts(self, tenant):
        return {m.__name__: lifecycle.rows_of(m, tenant).count() for m in lifecycle.account_models()}

    def test_export_zip(self):
        export = lifecycle.request_export(self.demo)
        export.refresh_from_db()
        self.assertEqual(export.status, "ready", export.error)
        with zipfile.ZipFile(export.file.open("rb")) as zf:
            names = zf.namelist()
            self.assertIn("README.txt", names)
            self.assertIn("users.csv", names)
            self.assertIn(f"receipts/{self.report.reference.replace('/', '-')}/{self.line_pk}-"
                          f"{self.receipt_name.rsplit('/', 1)[-1]}", names)
            reports = list(csv.DictReader(io.StringIO(zf.read("expenses_expensereport.csv").decode("utf-8-sig"))))
            self.assertEqual(len(reports), self.counts(self.demo)["ExpenseReport"])
            self.assertTrue(all(r["tenant_id"] == str(self.demo.pk) for r in reports))
            users = zf.read("users.csv").decode()
            self.assertIn("admin@example.com", users)
            self.assertNotIn("pbkdf2", users)
            self.assertNotIn("admin@second.example.com", users)

    def test_download_page(self):
        admin = User.objects.get(email="admin@example.com")
        export = lifecycle.request_export(self.demo, admin)
        self.client.force_login(admin)
        from .testing import switch

        switch(self.client, self.demo, "admin")
        r = self.client.get(reverse("tenants:account_settings"))
        self.assertContains(r, "Export all data")
        self.assertContains(r, reverse("tenants:export_download", args=[export.pk]))
        r = self.client.get(reverse("tenants:export_download", args=[export.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(b"".join(r.streaming_content).startswith(b"PK"))
        switch(self.client, self.second, "admin")                 # another account cannot reach it
        self.assertEqual(self.client.get(reverse("tenants:export_download", args=[export.pk])).status_code, 404)

    def test_purge_expired(self):
        export = lifecycle.request_export(self.demo)
        AccountExport.all_tenants.filter(pk=export.pk).update(expires_at="2000-01-01T00:00:00Z")
        self.assertEqual(lifecycle.purge_exports(), 1)
        self.assertFalse(AccountExport.all_tenants.exists())

    def test_delete_account(self):
        from expenses.models import ExpenseReport

        second_before = self.counts(self.second)
        only_demo = set(Membership.all_tenants.filter(tenant=self.demo).values_list("user__email", flat=True)) - set(
            Membership.all_tenants.filter(tenant=self.second).values_list("user__email", flat=True))
        history_ids = list(lifecycle.rows_of(ExpenseReport, self.demo).values_list("pk", flat=True))
        with self.assertRaises(ValueError):
            lifecycle.delete_account(self.demo.pk)               # must be deactivated first
        Tenant.objects.filter(pk=self.demo.pk).update(is_active=False)
        with self.captureOnCommitCallbacks(execute=True):
            lifecycle.delete_account(self.demo.pk)
        self.assertFalse(Tenant.objects.filter(slug="demo").exists())
        self.assertEqual(self.counts(self.second), second_before)
        self.assertFalse(ExpenseReport.history.model.objects.filter(id__in=history_ids).exists())
        self.assertFalse(Tenant.history.filter(id=self.demo.pk).exists())       # the account's own history too
        self.assertFalse(User.objects.filter(email__in=only_demo).exists())
        self.assertTrue(User.objects.filter(email="admin@example.com").exists())      # also in Second Company
        self.assertFalse((os.path.exists(os.path.join(MEDIA, self.receipt_name))))

    def test_admin_delete_confirmation(self):
        owner = User.objects.create_superuser("owner", "owner@example.com", "pw")
        self.client.force_login(owner)
        url = reverse("admin:tenants_tenant_changelist")
        r = self.client.post(url, {"action": "delete_permanently", "_selected_action": [self.demo.pk]}, follow=True)
        self.assertContains(r, "Deactivate Demo Company first")
        Tenant.objects.filter(pk=self.demo.pk).update(is_active=False)
        r = self.client.post(url, {"action": "delete_permanently", "_selected_action": [self.demo.pk]})
        self.assertContains(r, "Type the account ID")
        self.client.post(url, {"action": "delete_permanently", "_selected_action": [self.demo.pk],
                               "confirm_slug": "wrong"})
        self.assertTrue(Tenant.objects.filter(pk=self.demo.pk).exists())
        self.client.post(url, {"action": "delete_permanently", "_selected_action": [self.demo.pk],
                               "confirm_slug": "demo"})
        self.assertFalse(Tenant.objects.filter(pk=self.demo.pk).exists())
