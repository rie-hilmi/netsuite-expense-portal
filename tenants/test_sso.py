"""Single sign-on (tenants/sso.py) against a simulated OpenID Connect provider."""
import time
from unittest import mock
from urllib.parse import parse_qs, urlparse

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.urls import reverse

from expenses.models import Employee
from .models import LoginAttempt, Membership, SsoConfig
from .test_security import enable_two_factor
from .testing import TenantTestCase

User = get_user_model()
ISSUER = "https://login.example-idp.com/abc/v2.0"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
DOC = {"issuer": ISSUER, "authorization_endpoint": "https://login.example-idp.com/authorize",
       "token_endpoint": "https://login.example-idp.com/token", "jwks_uri": "https://login.example-idp.com/keys"}


class FakeResponse:
    def __init__(self, data, status=200):
        self.data, self.status_code = data, status

    def json(self):
        return self.data

    def raise_for_status(self):
        pass


class Provider:
    """Answers discovery and token requests; signs ID tokens with KEY."""

    def __init__(self):
        self.claims = {}
        self.nonce = None

    def get(self, url, **kwargs):
        assert url == ISSUER + "/.well-known/openid-configuration"
        return FakeResponse(DOC)

    def post(self, url, data=None, **kwargs):
        assert data["code_verifier"] and data["client_secret"] == "s3cret"
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": "client-1", "sub": "u1", "iat": now, "exp": now + 300, "nonce": self.nonce,
                  **self.claims}
        return FakeResponse({"id_token": jwt.encode(claims, KEY, algorithm="RS256")})

    def jwks(self, uri):
        return mock.Mock(get_signing_key_from_jwt=lambda token: mock.Mock(key=KEY.public_key()))


class SsoBase(TenantTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.provider = Provider()
        for target, fn in (("tenants.sso.requests.get", self.provider.get),
                           ("tenants.sso.requests.post", self.provider.post),
                           ("tenants.sso.jwks_client", self.provider.jwks)):
            patcher = mock.patch(target, side_effect=fn)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.config = SsoConfig.objects.create(enabled=True, issuer=ISSUER, client_id="client-1",
                                               client_secret="s3cret", email_domains="acme.com")
        self.user = User.objects.create_user("ann@acme.com", "ann@acme.com", "pw-123456789")

    def sign_in(self, email="ann@acme.com", **claims):
        r = self.client.get(reverse("sso_start"), {"email": email})
        self.assertEqual(r.status_code, 302, getattr(r, "content", b"")[:300])
        query = parse_qs(urlparse(r["Location"]).query)
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertIn("login.example-idp.com", r["Content-Security-Policy"])      # form-action allows the redirect
        self.provider.nonce = query["nonce"][0]
        self.provider.claims = {"email": email, **claims}
        return self.client.get(reverse("sso_callback"), {"code": "abc", "state": query["state"][0]})


class SsoTests(SsoBase):
    def test_sign_in_existing_member(self):
        r = self.sign_in()
        self.assertEqual(r.status_code, 302)
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.user.pk)
        self.assertEqual(self.client.session["sso_tenant"], self.tenant.pk)
        self.assertTrue(LoginAttempt.objects.filter(stage="sso", successful=True).exists())

    def test_wrong_state_and_nonce(self):
        self.client.get(reverse("sso_start"), {"email": "ann@acme.com"})
        r = self.client.get(reverse("sso_callback"), {"code": "abc", "state": "forged"})
        self.assertContains(r, "expired", status_code=400)
        r = self.client.get(reverse("sso_start"), {"email": "ann@acme.com"})
        query = parse_qs(urlparse(r["Location"]).query)
        self.provider.nonce = "other"
        self.provider.claims = {"email": "ann@acme.com"}
        r = self.client.get(reverse("sso_callback"), {"code": "abc", "state": query["state"][0]})
        self.assertContains(r, "nonce", status_code=400)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_bad_signature_refused(self):
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with mock.patch("tenants.sso.jwks_client",
                        side_effect=lambda uri: mock.Mock(get_signing_key_from_jwt=lambda t: mock.Mock(key=other.public_key()))):
            r = self.sign_in()
        self.assertContains(r, "could not be verified", status_code=400)

    def test_employee_gets_a_login(self):
        Employee.objects.create(ns_id="77", name="Budi Santoso", email="budi@acme.com", is_active=True)
        r = self.sign_in("budi@acme.com")
        self.assertEqual(r.status_code, 302)
        budi = User.objects.get(email="budi@acme.com")
        self.assertFalse(budi.has_usable_password())
        self.assertTrue(Membership.objects.filter(user=budi).exists())
        self.assertEqual(Employee.objects.get(email="budi@acme.com").user, budi)

    def test_stranger_refused(self):
        self.assertContains(self.sign_in("eve@acme.com"), "has no access", status_code=400)
        self.config.create_logins = False
        self.config.save()
        Employee.objects.create(ns_id="78", name="Cici", email="cici@acme.com", is_active=True)
        self.assertContains(self.sign_in("cici@acme.com"), "has no access", status_code=400)

    def test_unverified_email_refused(self):
        self.assertContains(self.sign_in(email_verified=False), "not verified", status_code=400)

    def test_unknown_address(self):
        r = self.client.get(reverse("sso_start"), {"email": "x@nowhere.com"})
        self.assertContains(r, "not set up for this address")

    def test_two_factor_skipped_for_sso(self):
        enable_two_factor(self.user)
        self.tenant.require_two_factor = True
        self.tenant.save()
        self.sign_in()
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)

    def test_enforced(self):
        self.config.enforce = True
        self.config.save()
        self.client.force_login(self.user)                    # password session
        r = self.client.get("/")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r["Location"].startswith(reverse("sso_start")))
        self.sign_in()
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_enforced_admin_keeps_password(self):
        self.config.enforce = True
        self.config.save()
        Membership.objects.filter(user=self.user).update(is_admin=True)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_enforced_api_refused(self):
        from rest_framework.test import APIClient

        self.config.enforce = True
        self.config.save()
        api = APIClient()
        token = api.post("/api/v1/auth/token/", {"username": "ann@acme.com", "password": "pw-123456789"},
                         format="json").json()["access"]
        r = api.get("/api/v1/me/", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(r.status_code, 403)
        self.assertIn("single sign-on", r.json()["detail"])

    def test_settings_page(self):
        Membership.objects.filter(user=self.user).update(is_admin=True)
        self.client.force_login(self.user)
        r = self.client.get(reverse("tenants:sso_settings"))
        self.assertContains(r, "/accounts/sso/callback/")
        r = self.client.post(reverse("tenants:sso_settings"), {
            "enabled": "on", "provider": "google", "issuer": ISSUER, "client_id": "client-2", "client_secret": "",
            "email_domains": "", "create_logins": "on"})
        self.assertContains(r, "enter your company")
        r = self.client.post(reverse("tenants:sso_settings"), {
            "enabled": "on", "provider": "entra", "issuer": ISSUER, "client_id": "client-2", "client_secret": "",
            "email_domains": "acme.com", "create_logins": "on"})
        self.assertEqual(r.status_code, 302)
        self.config.refresh_from_db()
        self.assertEqual((self.config.client_id, self.config.client_secret), ("client-2", "s3cret"))   # secret kept


class MobileSsoTests(SsoBase):
    """The app: system browser → provider → app_redirect?code=… → POST /auth/sso/token/."""

    VERIFIER = "v" * 64

    def challenge(self, verifier=None):
        import base64
        import hashlib

        digest = hashlib.sha256((verifier or self.VERIFIER).encode()).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

    def app_code(self, redirect_uri="claimbucket://sso"):
        r = self.client.get(reverse("sso_start"), {"email": "ann@acme.com", "app_redirect": redirect_uri,
                                                   "code_challenge": self.challenge()})
        self.assertEqual(r.status_code, 302, r.content[:300])
        query = parse_qs(urlparse(r["Location"]).query)
        self.provider.nonce = query["nonce"][0]
        self.provider.claims = {"email": "ann@acme.com"}
        r = self.client.get(reverse("sso_callback"), {"code": "abc", "state": query["state"][0]})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r["Location"].startswith("claimbucket://sso?code="))
        self.assertNotIn("_auth_user_id", self.client.session)          # no web session for the app
        return parse_qs(urlparse(r["Location"]).query)["code"][0]

    def test_full_flow_and_enforced_account(self):
        from rest_framework.test import APIClient

        self.config.enforce = True
        self.config.save()
        code = self.app_code()
        api = APIClient()
        r = api.post("/api/v1/auth/sso/token/", {"code": code, "code_verifier": self.VERIFIER}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        access = r.json()["access"]
        r = api.get("/api/v1/me/", HTTP_AUTHORIZATION=f"Bearer {access}")
        self.assertEqual(r.status_code, 200, r.content)       # accepted although the account requires SSO
        r = api.post("/api/v1/auth/sso/token/", {"code": code, "code_verifier": self.VERIFIER}, format="json")
        self.assertEqual(r.status_code, 400)                  # once only

    def test_wrong_verifier(self):
        from rest_framework.test import APIClient

        code = self.app_code()
        r = APIClient().post("/api/v1/auth/sso/token/", {"code": code, "code_verifier": "w" * 64}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_unregistered_redirect_refused(self):
        r = self.client.get(reverse("sso_start"), {"email": "ann@acme.com", "app_redirect": "evil://steal",
                                                   "code_challenge": self.challenge()})
        self.assertEqual(r.status_code, 400)
