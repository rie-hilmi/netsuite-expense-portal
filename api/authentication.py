"""
JWT authentication that also activates the account and role.

The mobile app sends `X-Role: <account id>:<role key>` (from GET /me/ → `roles`).
Without it, the role the user last worked in is used (as at web login).
Session-authenticated calls use the account and role chosen in the browser.
"""
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework import exceptions
from rest_framework.permissions import IsAuthenticated
from rest_framework_simplejwt.authentication import JWTAuthentication

from tenants import roles
from tenants.context import _current, _role


def activate_for(request, user, token=None):
    choices = roles.choices_for(user)
    wanted = request.headers.get("X-Role", "").strip()
    if wanted:
        choice = roles.find(user, wanted, choices)
        if choice is None:
            raise exceptions.PermissionDenied("X-Role is not one of your roles (see GET /me/).")
    else:
        choice = roles.default_choice(user, choices)
    if choice is None:
        raise exceptions.PermissionDenied("This login has no access to any account.")
    if choice.tenant.require_two_factor:
        from tenants.security import has_two_factor

        if not has_two_factor(user):
            raise exceptions.PermissionDenied(f"{choice.tenant.name} requires two-factor authentication: "
                                              "set it up in the portal (user menu → Security) first.")
    via_sso = token is not None and token.get("sso_tenant") == choice.tenant.pk   # tokens from /auth/sso/token/
    if choice.role_key != "admin" and not via_sso:
        from tenants.models import SsoConfig

        if SsoConfig.all_tenants.filter(tenant=choice.tenant, enabled=True, enforce=True).exists():
            raise exceptions.PermissionDenied(f"{choice.tenant.name} requires single sign-on: sign in with "
                                              "single sign-on in the app (see /auth/sso/token/).")
    _current.set(choice.tenant)   # reset by TenantMiddleware when the request ends
    from tenants.context import activate_time_zone

    activate_time_zone(choice.tenant)
    _role.set((user.pk, choice.role_key))
    request._request.tenant, request._request.role_choice = choice.tenant, choice
    request._request.role_choices = choices
    return choice


class TenantJWTAuthentication(JWTAuthentication):
    def authenticate(self, request):
        result = super().authenticate(request)
        if result is not None:
            activate_for(request, result[0], result[1])
        return result


class InAccount(IsAuthenticated):
    """
    Default API permission: signed in, and working in a account. Activates the account
    and role when authentication did not (session calls already have them; forced
    authentication in tests does not).
    """

    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        from tenants.context import get_current_tenant

        if get_current_tenant() is None:
            activate_for(request, request.user)
        return True


class TenantJWTScheme(OpenApiAuthenticationExtension):
    target_class = "api.authentication.TenantJWTAuthentication"
    name = "jwtAuth"

    def get_security_definition(self, auto_schema):
        return {"type": "http", "scheme": "bearer", "bearerFormat": "JWT",
                "description": "Access token from POST /auth/token/. Optional header X-Role: <key from GET /me/ "
                               "roles> chooses the account and role (default: the one last used)."}
