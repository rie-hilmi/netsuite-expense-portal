"""Monitoring (tenants/monitoring.py): deep health check and owner alerts."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import override_settings
from django.utils import timezone

from . import monitoring
from .models import Heartbeat
from .testing import TenantTestCase

User = get_user_model()
WORKER = {"name": "test", "orm": "default", "sync": False}


@override_settings(Q_CLUSTER=WORKER, HEALTHZ_TOKEN="", OPS_ALERT_EMAILS=["ops@example.com"])
class MonitoringTests(TenantTestCase):
    def test_deep_health_ok_and_failing(self):
        monitoring.beat()
        r = self.client.get("/healthz/deep/")
        self.assertEqual(r.status_code, 200, r.json())
        Heartbeat.objects.filter(name="worker").update(at=timezone.now() - timedelta(hours=1))
        r = self.client.get("/healthz/deep/")
        self.assertEqual(r.status_code, 503)
        self.assertEqual([c["name"] for c in r.json()["checks"] if not c["ok"]], ["worker"])

    @override_settings(HEALTHZ_TOKEN="tok")
    def test_token(self):
        self.assertEqual(self.client.get("/healthz/deep/").status_code, 403)
        monitoring.beat()
        self.assertEqual(self.client.get("/healthz/deep/?token=tok").status_code, 200)
        self.assertEqual(self.client.get("/healthz/deep/", HTTP_X_HEALTH_TOKEN="tok").status_code, 200)

    def test_failed_jobs(self):
        from django_q.models import Task

        Task.objects.create(id="a" * 32, name="n", func="expenses.tasks.push_report", started=timezone.now(),
                            stopped=timezone.now(), success=False)
        check = monitoring._failed_jobs()
        self.assertFalse(check.ok)
        self.assertIn("expenses.tasks.push_report", check.detail)

    def test_alert_once_then_resolved(self):
        Heartbeat.objects.create(name="worker", at=timezone.now() - timedelta(hours=2))
        with override_settings(MONITOR_QUEUE_MAX=-1):        # queue problem
            monitoring.check_operations()
            self.assertEqual(len(mail.outbox), 1)
            self.assertIn("queue", mail.outbox[0].subject)
            self.assertEqual(mail.outbox[0].to, ["ops@example.com"])
            monitoring.check_operations()                     # still within the hour: no new e-mail
            self.assertEqual(len(mail.outbox), 1)
        monitoring.check_operations()
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("Resolved: queue", mail.outbox[1].subject)
        self.assertFalse(Heartbeat.objects.filter(name__startswith="alert:").exists())

    @override_settings(OPS_ALERT_EMAILS=[])
    def test_default_recipients_are_owners(self):
        User.objects.create_superuser("own", "own@example.com", "pw")
        self.assertEqual(monitoring.alert_recipients(), ["own@example.com"])

    def test_admin_status_page(self):
        owner = User.objects.create_superuser("own", "own@example.com", "pw")
        self.client.force_login(owner)
        r = self.client.get("/admin/tenants/heartbeat/")
        self.assertContains(r, "Database: answers")
