"""Two-factor authentication (TOTP), account password rules, inactivity timeout; web and API."""
import time

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.urls import reverse
from rest_framework.test import APIClient

from . import security
from .models import Membership, TwoFactor
from .testing import TenantTestCase

User = get_user_model()


def enable_two_factor(user):
    tf = TwoFactor.objects.create(user=user, secret=security.new_secret())
    assert security.confirm(tf, security.code_at(tf.secret))
    TwoFactor.objects.filter(pk=tf.pk).update(last_step=0)     # let the tests use the current code again
    return tf


class TotpTests(TenantTestCase):
    def test_rfc6238_vector(self):
        secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"           # "12345678901234567890"
        self.assertEqual(security._code(secret, 59 // 30), "287082")
        self.assertEqual(security.matching_step(secret, "287 082", when=59), 1)
        self.assertIsNone(security.matching_step(secret, "287082", after_step=1, when=59))   # used once

    def test_codes_work_once_and_recovery_codes(self):
        user = User.objects.create_user("u", "u@example.com", "pw")
        tf = enable_two_factor(user)
        code = security.code_at(tf.secret)
        self.assertTrue(security.verify(user, code))
        self.assertFalse(security.verify(user, code))                        # replay refused
        codes = security.new_recovery_codes(tf)
        self.assertTrue(security.verify(user, codes[0].upper()))
        self.assertFalse(security.verify(user, codes[0]))                    # each recovery code once


class LoginTests(TenantTestCase):
    def setUp(self):
        self.user = User.objects.create_user("sam@example.com", "sam@example.com", "Secret-pass-1")

    def test_login_asks_for_the_code(self):
        tf = enable_two_factor(self.user)
        resp = self.client.post(reverse("login"), {"username": "sam@example.com", "password": "Secret-pass-1"})
        self.assertRedirects(resp, reverse("login_code"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)               # not signed in yet
        self.assertContains(self.client.post(reverse("login_code"), {"code": "000000"}), "not right")
        resp = self.client.post(reverse("login_code"), {"code": security.code_at(tf.secret)})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.user.pk)

    def test_too_many_wrong_codes(self):
        enable_two_factor(self.user)
        self.client.post(reverse("login"), {"username": "sam@example.com", "password": "Secret-pass-1"})
        for _ in range(5):
            resp = self.client.post(reverse("login_code"), {"code": "000000"})
        self.assertRedirects(resp, reverse("login"), fetch_redirect_response=False)

    def test_without_two_factor_login_is_as_before(self):
        resp = self.client.post(reverse("login"), {"username": "sam@example.com", "password": "Secret-pass-1"})
        self.assertNotEqual(resp.url, reverse("login_code"))

    def test_account_that_requires_it(self):
        self.tenant.require_two_factor = True
        self.tenant.save()
        self.client.force_login(self.user)
        resp = self.client.get("/")
        self.assertRedirects(resp, reverse("security"), fetch_redirect_response=False)
        page = self.client.get(reverse("security"))
        self.assertContains(page, "requires")
        self.client.post(reverse("security"), {"action": "start"})
        tf = TwoFactor.objects.get(user=self.user)
        self.assertContains(self.client.get(reverse("security")), "data:image/svg+xml")   # the QR code
        resp = self.client.post(reverse("security"), {"action": "confirm", "code": security.code_at(tf.secret)})
        self.assertContains(resp, "recovery codes")
        self.assertNotEqual(self.client.get("/").get("Location"), reverse("security"))
        # it cannot be turned off while an account requires it
        resp = self.client.post(reverse("security"), {"action": "disable", "code": security.code_at(tf.secret, time.time() + 30)})
        self.assertContains(resp, "cannot be turned off")

    def test_session_timeout(self):
        self.tenant.session_timeout_minutes = 15
        self.tenant.save()
        self.client.force_login(self.user)
        self.client.get("/")
        self.assertEqual(self.client.session.get_expiry_age(), 15 * 60)


class PasswordRuleTests(TenantTestCase):
    def setUp(self):
        self.user = User.objects.create_user("sam@example.com", "sam@example.com", "Secret-pass-1")

    def test_strictest_rules_of_the_persons_accounts(self):
        from .models import Tenant

        other = Tenant.objects.create(name="Strict", slug="strict", min_password_length=14, password_complexity=True)
        Membership.all_tenants.create(tenant=other, user=self.user)
        self.assertEqual(security.password_rules(self.user), (14, True))
        with self.assertRaises(ValidationError) as ctx:
            security.check_password("longbutsimple1", self.user)
        self.assertIn("upper-case", " ".join(ctx.exception.messages))
        security.check_password("Long-Enough-Pass-9", self.user)

    def test_change_password_page(self):
        self.tenant.min_password_length = 12
        self.tenant.save()
        self.client.force_login(self.user)
        url = reverse("security")
        resp = self.client.post(url, {"action": "password", "old_password": "wrong", "new_password1": "x",
                                      "new_password2": "x"})
        self.assertContains(resp, "current password is not right")
        resp = self.client.post(url, {"action": "password", "old_password": "Secret-pass-1",
                                      "new_password1": "Short-1", "new_password2": "Short-1"})
        self.assertContains(resp, "at least 12 characters")
        self.client.post(url, {"action": "password", "old_password": "Secret-pass-1",
                               "new_password1": "A-much-longer-pass-7", "new_password2": "A-much-longer-pass-7"})
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("A-much-longer-pass-7"))

    def test_admin_cannot_require_two_factor_before_using_it(self):
        Membership.objects.filter(user=self.user).update(is_admin=True)
        self.client.force_login(self.user)
        resp = self.client.post(reverse("tenants:account_settings"), {
            "name": "Test Company", "time_zone": "", "require_two_factor": "on", "min_password_length": "8"})
        self.assertContains(resp, "Set up two-factor authentication for yourself first")


class ApiTests(TenantTestCase):
    def setUp(self):
        self.user = User.objects.create_user("sam@example.com", "sam@example.com", "Secret-pass-1")

    def test_api_login_needs_the_code(self):
        tf = enable_two_factor(self.user)
        api = APIClient()
        resp = api.post("/api/v1/auth/token/", {"username": "sam@example.com", "password": "Secret-pass-1"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("otp", resp.json())
        resp = api.post("/api/v1/auth/token/", {"username": "sam@example.com", "password": "Secret-pass-1",
                                                "otp": security.code_at(tf.secret)})
        self.assertEqual(resp.status_code, 200)

    def test_account_requiring_two_factor_refuses_api_use_without_it(self):
        self.tenant.require_two_factor = True
        self.tenant.save()
        api = APIClient()
        token = api.post("/api/v1/auth/token/", {"username": "sam@example.com", "password": "Secret-pass-1"}).json()
        api.credentials(HTTP_AUTHORIZATION=f"Bearer {token['access']}")
        resp = api.get("/api/v1/me/")
        self.assertEqual(resp.status_code, 403)
        self.assertIn("requires two-factor", resp.json()["detail"])
