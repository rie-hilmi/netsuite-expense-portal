"""
Single sign-on with OpenID Connect (authorization code flow with PKCE), configured per account
(Setup → Account settings → Single sign-on). Works with Microsoft Entra ID, Google Workspace, Okta, Keycloak and
any provider that publishes `/.well-known/openid-configuration`.

1. The person enters their e-mail on "Sign in with single sign-on" (`start`). The account is the one whose SSO
   e-mail domains match, or where that login is a member. Several matches: they pick the account.
2. They are sent to the provider with a random state, nonce and PKCE verifier kept in the session.
3. `callback` exchanges the code, verifies the ID token (signature from the provider's JWKS, issuer, audience,
   expiry, nonce) and reads the e-mail (`email`, else `preferred_username` / `upn` for Entra).
4. The login is the one with that e-mail and access to the account; with "create logins for employees", an
   active employee of the account without a login gets one (within the plan's user limit).
5. The person is signed in to that account. The provider's own MFA applies: ClaimBucket's two-factor step is
   skipped for that session. With "require single sign-on", everyone except account administrators must come
   through the provider (AccountSecurityMiddleware); the API refuses password tokens for them.
"""
import base64
import hashlib
import logging
import secrets
from urllib.parse import urlencode, urlparse

import jwt
import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.core.cache import cache
from django.shortcuts import redirect, render
from django.urls import reverse

logger = logging.getLogger("tenants.sso")
SESSION = "sso_pending"
SSO_TENANT = "sso_tenant"          # session: the account this session signed in to through its provider
TIMEOUT = 10


class SsoError(Exception):
    pass


def redirect_uri() -> str:
    return settings.PORTAL_BASE_URL + reverse("sso_callback")


def discovery(issuer: str) -> dict:
    issuer = issuer.rstrip("/")
    key = "oidc:" + hashlib.sha256(issuer.encode()).hexdigest()
    doc = cache.get(key)
    if doc is None:
        try:
            response = requests.get(f"{issuer}/.well-known/openid-configuration", timeout=TIMEOUT)
            response.raise_for_status()
            doc = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise SsoError(f"Could not read the provider's configuration from {issuer}: {exc}") from exc
        for needed in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not doc.get(needed):
                raise SsoError(f"The provider's configuration has no {needed}.")
        cache.set(key, doc, 3600)
    return doc


def jwks_client(uri):
    return jwt.PyJWKClient(uri, cache_keys=True, timeout=TIMEOUT)


def configs_for(email: str):
    """The enabled SSO configurations that apply to this address (by domain, or by membership)."""
    from .models import Membership, SsoConfig

    email = (email or "").strip().lower()
    domain = email.rsplit("@", 1)[-1] if "@" in email else ""
    member_of = set(Membership.all_tenants.filter(user__email__iexact=email, is_active=True)
                    .values_list("tenant_id", flat=True))
    out = []
    for config in SsoConfig.all_tenants.filter(enabled=True, tenant__is_active=True).select_related("tenant"):
        if (domain and domain in config.domains) or config.tenant_id in member_of:
            out.append(config)
    return out


def _pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def authorization_url(request, config, email="", next_url="", app=None):
    doc = discovery(config.issuer)
    verifier, challenge = _pkce()
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    request.session[SESSION] = {"state": state, "nonce": nonce, "verifier": verifier, "config": config.pk,
                                "next": next_url if next_url.startswith("/") and not next_url.startswith("//") else "",
                                "app": app}
    params = {"response_type": "code", "client_id": config.client_id, "redirect_uri": redirect_uri(),
              "scope": "openid email profile", "state": state, "nonce": nonce,
              "code_challenge": challenge, "code_challenge_method": "S256"}
    if email:
        params["login_hint"] = email
    if config.provider == config.Provider.GOOGLE and len(config.domains) == 1:
        params["hd"] = config.domains[0]
    return f"{doc['authorization_endpoint']}?{urlencode(params)}"


def verify_id_token(config, doc, id_token, nonce) -> dict:
    try:
        key = jwks_client(doc["jwks_uri"]).get_signing_key_from_jwt(id_token).key
        claims = jwt.decode(id_token, key, algorithms=["RS256", "RS384", "RS512", "ES256", "PS256"],
                            audience=config.client_id, issuer=doc.get("issuer", config.issuer.rstrip("/")),
                            options={"require": ["exp", "iat", "iss", "aud", "sub"]}, leeway=60)
    except jwt.PyJWTError as exc:
        raise SsoError(f"The sign-in token could not be verified ({exc}).") from exc
    if claims.get("nonce") != nonce:
        raise SsoError("The sign-in token does not belong to this sign-in (nonce).")
    return claims


def email_from(claims) -> str:
    if claims.get("email_verified") is False:
        raise SsoError("Your provider says this e-mail address is not verified.")
    email = claims.get("email") or claims.get("preferred_username") or claims.get("upn") or ""
    if "@" not in email:
        raise SsoError("Your provider did not send an e-mail address. Ask your administrator to add the "
                       "'email' claim.")
    return email.strip().lower()


def find_login(config, email):
    """The login for this e-mail with access to the account, creating it for an active employee if allowed."""
    from expenses.models import Employee

    from .context import tenant_context
    from .models import Membership
    from .usage import user_limit_problem

    if config.domains and email.rsplit("@", 1)[-1] not in config.domains and config.provider == config.Provider.GOOGLE:
        raise SsoError("This Google account is not one of the account's e-mail domains.")
    User = get_user_model()
    user = User.objects.filter(email__iexact=email, is_active=True).order_by("pk").first()
    with tenant_context(config.tenant):
        if user is not None and Membership.objects.filter(user=user, is_active=True).exists():
            return user
        employee = Employee.objects.filter(email__iexact=email, is_active=True).first()
        if employee is None or not config.create_logins:
            raise SsoError(f"{email} has no access to {config.tenant.name}. Ask your administrator.")
        if user is not None and Membership.objects.filter(user=user, is_active=False).exists():
            raise SsoError(f"Your access to {config.tenant.name} was removed. Ask your administrator.")
        problem = user_limit_problem(config.tenant)
        if problem:
            raise SsoError(problem)
        if user is None:
            first, _, last = employee.name.partition(" ")
            user = User.objects.create_user(username=email, email=email, first_name=first, last_name=last)
            user.set_unusable_password()
            user.save(update_fields=["password"])
        Membership.objects.get_or_create(user=user, defaults={"is_active": True})
        Employee.objects.filter(email__iexact=email, user=None).update(user=user)
        logger.info("SSO created access for %s in %s", email, config.tenant.slug)
        return user


# --- views ------------------------------------------------------------------------------------------------
def start(request):
    """'Sign in with single sign-on': ask the e-mail, find the account, send to the provider."""
    from .models import SsoConfig

    email = (request.GET.get("email") or "").strip()
    next_url = request.GET.get("next", "")
    account = request.GET.get("account", "")
    app = _app_request(request)
    if app is False:
        return render(request, "registration/sso_start.html", {"error": "This app is not allowed to sign in here."},
                      status=400)
    context = {"email": email, "next": next_url, "app": app}
    if email:
        configs = configs_for(email)
        if account:
            configs = [c for c in configs if c.tenant.slug == account]
        if not configs:
            context["error"] = "Single sign-on is not set up for this address. Sign in with your password."
        elif len(configs) > 1:
            context["choices"] = configs
        else:
            try:
                url = authorization_url(request, configs[0], email, next_url, app=app)
            except SsoError as exc:
                context["error"] = str(exc)
            else:
                request.csp_form_action = [_origin(url)]       # the browser follows the redirect from a form
                return redirect(url)
    context["any_sso"] = SsoConfig.all_tenants.filter(enabled=True).exists()
    return render(request, "registration/sso_start.html", context)


def _origin(url):
    parts = urlparse(url)
    return f"{parts.scheme}://{parts.netloc}"


def callback(request):
    from .context import tenant_context
    from .middleware import set_choice
    from .models import SsoConfig
    from . import lockout, roles

    pending = request.session.pop(SESSION, None)
    try:
        if not pending or not secrets.compare_digest(request.GET.get("state", ""), pending["state"]):
            raise SsoError("This sign-in expired or was started in another browser. Please try again.")
        if request.GET.get("error"):
            raise SsoError(f"Your provider refused the sign-in: {request.GET.get('error_description') or request.GET['error']}")
        config = SsoConfig.all_tenants.select_related("tenant").filter(pk=pending["config"], enabled=True).first()
        if config is None or not config.tenant.is_active:
            raise SsoError("Single sign-on is no longer enabled for this account.")
        doc = discovery(config.issuer)
        try:
            response = requests.post(doc["token_endpoint"], timeout=TIMEOUT, data={
                "grant_type": "authorization_code", "code": request.GET.get("code", ""),
                "redirect_uri": redirect_uri(), "client_id": config.client_id,
                "client_secret": config.client_secret, "code_verifier": pending["verifier"]})
            tokens = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise SsoError(f"Could not reach your provider: {exc}") from exc
        if response.status_code != 200 or "id_token" not in tokens:
            raise SsoError(f"Your provider did not accept the sign-in: {tokens.get('error_description') or tokens.get('error') or response.status_code}")
        claims = verify_id_token(config, doc, tokens["id_token"], pending["nonce"])
        email = email_from(claims)
        user = find_login(config, email)
    except SsoError as exc:
        lockout.record(request, request.GET.get("login_hint", ""), False, stage="sso")
        return render(request, "registration/sso_start.html", {"error": str(exc)}, status=400)
    if pending.get("app"):            # the mobile app: hand it a one-time code, no web session
        lockout.record(request, email, True, stage="sso")
        return _app_redirect(pending["app"], user, config)
    request._sso_login = True
    login(request, user, backend="tenants.backends.EmailBackend")
    request.session[SSO_TENANT] = config.tenant_id
    choice = next((c for c in roles.choices_for(user) if c.tenant.pk == config.tenant_id), None)
    if choice is not None:
        with tenant_context(config.tenant):
            set_choice(request, choice)
    return redirect(pending.get("next") or "/")


# --- the mobile app -------------------------------------------------------------------------------------
# 1. The app opens /accounts/sso/?email=…&app_redirect=<registered URI>&code_challenge=<S256 of a verifier>
#    in the system browser.
# 2. After the provider, ClaimBucket redirects to app_redirect?code=<one-time code> (valid 2 minutes, once).
# 3. The app posts code + code_verifier to /api/v1/auth/sso/token/ and gets access and refresh tokens; they
#    carry the account (claim sso_tenant), so an account that requires single sign-on accepts them.
APP_CODE_SECONDS = 120


def _app_request(request):
    """None (web sign-in), the app parameters, or False when the redirect URI is not registered."""
    redirect_to = request.GET.get("app_redirect", "")
    if not redirect_to:
        return None
    challenge = request.GET.get("code_challenge", "")
    if redirect_to not in settings.MOBILE_SSO_REDIRECTS or not (43 <= len(challenge) <= 128):
        return False
    return {"redirect": redirect_to, "challenge": challenge}


def _app_redirect(app, user, config):
    from urllib.parse import urlparse

    from django.http import HttpResponseRedirect

    code = secrets.token_urlsafe(32)
    cache.set(f"sso-app:{hashlib.sha256(code.encode()).hexdigest()}",
              {"user": user.pk, "tenant": config.tenant_id, "challenge": app["challenge"]}, APP_CODE_SECONDS)

    class Redirect(HttpResponseRedirect):
        allowed_schemes = ["https", "http", urlparse(app["redirect"]).scheme]

    separator = "&" if "?" in app["redirect"] else "?"
    return Redirect(f"{app['redirect']}{separator}code={code}")


def redeem_app_code(code, verifier):
    """(user, tenant id) for a one-time app code and its PKCE verifier; raises SsoError otherwise."""
    key = f"sso-app:{hashlib.sha256((code or '').encode()).hexdigest()}"
    data = cache.get(key)
    cache.delete(key)                              # once, whatever happens
    if not data:
        raise SsoError("The code expired or was already used. Sign in again.")
    expected = base64.urlsafe_b64encode(hashlib.sha256((verifier or "").encode()).digest()).rstrip(b"=").decode()
    if not secrets.compare_digest(expected, data["challenge"]):
        raise SsoError("The code verifier does not match.")
    user = get_user_model().objects.filter(pk=data["user"], is_active=True).first()
    if user is None:
        raise SsoError("This login is no longer active.")
    return user, data["tenant"]
