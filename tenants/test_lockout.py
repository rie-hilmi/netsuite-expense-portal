"""Sign-in lockout (tenants/lockout.py): web, two-factor code step, API, admin unlock."""
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from . import lockout, security
from .models import LoginAttempt
from .test_security import enable_two_factor
from .testing import TenantTestCase

User = get_user_model()


@override_settings(LOGIN_MAX_FAILURES=3, LOGIN_IP_MAX_FAILURES=10, LOGIN_LOCKOUT_MINUTES=15)
class LockoutTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("ann@example.com", "ann@example.com", "right-pass-123")

    def login(self, password, email="ann@example.com"):
        return self.client.post(reverse("login"), {"username": email, "password": password})

    def test_locks_after_failures_even_with_right_password(self):
        for _ in range(2):
            self.assertContains(self.login("wrong"), "Invalid e-mail or password")
        self.assertContains(self.login("wrong"), "Too many failed sign-in attempts")     # the 3rd locks
        r = self.login("right-pass-123")
        self.assertContains(r, "Too many failed sign-in attempts")
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(LoginAttempt.objects.filter(locked_out=True).count(), 1)
        self.assertEqual(lockout.locked_minutes("ANN@example.com"), 15)

    def test_success_clears_the_count(self):
        self.login("wrong"); self.login("wrong")
        r = self.login("right-pass-123")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(LoginAttempt.objects.filter(successful=True, email="ann@example.com").exists())
        self.client.logout()
        self.login("wrong"); self.login("wrong")
        self.assertEqual(lockout.locked_minutes("ann@example.com"), 0)

    def test_unknown_addresses_lock_the_same_way(self):
        for _ in range(3):
            self.login("x", email="nobody@example.com")
        self.assertContains(self.login("x", email="nobody@example.com"), "Too many failed sign-in attempts")

    def test_ip_lock(self):
        for i in range(10):
            self.login("x", email=f"p{i}@example.com")
        self.assertGreater(lockout.locked_minutes("", "127.0.0.1"), 0)
        self.assertContains(self.login("right-pass-123"), "Too many failed sign-in attempts")

    def test_two_factor_code_failures_count(self):
        enable_two_factor(self.user)
        self.login("right-pass-123")
        for _ in range(3):
            self.client.post(reverse("login_code"), {"code": "000000"})
        self.assertEqual(LoginAttempt.objects.filter(stage="code", successful=False).count(), 3)
        self.assertGreater(lockout.locked_minutes("ann@example.com"), 0)
        r = self.login("right-pass-123")
        self.assertContains(r, "Too many failed sign-in attempts")

    def test_api_login_locks(self):
        api = APIClient()
        url = "/api/v1/auth/token/"
        for _ in range(3):
            api.post(url, {"username": "ann@example.com", "password": "bad"}, format="json")
        r = api.post(url, {"username": "ann@example.com", "password": "right-pass-123"}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("Too many", str(r.json()))

    def test_api_success_recorded(self):
        r = APIClient().post("/api/v1/auth/token/", {"username": "ann@example.com", "password": "right-pass-123"},
                             format="json")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(LoginAttempt.objects.filter(successful=True).exists())

    def test_admin_unlock(self):
        owner = User.objects.create_superuser("owner", "owner@example.com", "pw-owner-123")
        for _ in range(3):
            self.login("wrong")
        self.client.force_login(owner)
        r = self.client.post(reverse("admin:tenants_loginattempt_changelist"),
                             {"action": "unlock", "_selected_action": [LoginAttempt.objects.filter(email="ann@example.com").first().pk]})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(lockout.locked_minutes("ann@example.com"), 0)

    @override_settings(NUM_PROXIES=1)
    def test_client_ip_behind_proxy(self):
        from django.test import RequestFactory

        req = RequestFactory().get("/", HTTP_X_FORWARDED_FOR="1.2.3.4, 10.0.0.1", REMOTE_ADDR="10.0.0.2")
        self.assertEqual(lockout.client_ip(req), "10.0.0.1")
        req = RequestFactory().get("/", HTTP_X_FORWARDED_FOR="1.2.3.4", REMOTE_ADDR="10.0.0.2")
        self.assertEqual(lockout.client_ip(req), "1.2.3.4")
