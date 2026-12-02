"""
Login and permissions.

* Login is by **email address** (unique per person, case-insensitive), like NetSuite.
  A username without "@" still works, for a platform break-glass account.
* Permissions come only from the **active role** in the **active account**
  (see roles.py / context.py). Django's own user and group permissions are not
  used, so nothing granted in one account leaks into another. Superusers are
  platform operators and have every permission.
"""
from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.models import Permission

from .context import get_current_role, get_current_tenant
from .roles import ADMIN, EMPLOYEE

# What a account administrator may do: everything about their account, nothing platform-wide.
ADMIN_APPS = ("expenses", "tenants")
ADMIN_AUTH_MODELS = ()
NOT_FOR_ACCOUNT_ADMINS = {("tenants", "tenant")}


def account_admin_permissions():
    qs = Permission.objects.select_related("content_type")
    return {f"{p.content_type.app_label}.{p.codename}" for p in qs
            if (p.content_type.app_label in ADMIN_APPS
                or (p.content_type.app_label == "auth" and p.content_type.model in ADMIN_AUTH_MODELS))
            and (p.content_type.app_label, p.content_type.model) not in NOT_FOR_ACCOUNT_ADMINS}


class EmailBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, email=None, **kwargs):
        login = (email or username or kwargs.get(get_user_model().USERNAME_FIELD) or "").strip()
        if not login or password is None:
            return None
        from . import lockout

        if lockout.locked_minutes(login, lockout.client_ip(request)):
            lockout.record(request, login, False, locked_out=True)
            return None
        user = self._check(login, password)
        if user is None:
            lockout.record(request, login, False)
        return user

    def _check(self, login, password):
        User = get_user_model()
        if "@" in login:
            user = User.objects.filter(email__iexact=login).order_by("pk").first()
        else:
            user = User.objects.filter(username=login).first()
        if user is None:
            User().set_password(password)  # same timing as a wrong password
            return None
        if user.check_password(password) and self.user_can_authenticate(user):
            return user
        return None

    # --- permissions ------------------------------------------------------------
    def _get_user_permissions(self, user_obj):
        return Permission.objects.none()

    def _get_group_permissions(self, user_obj):
        return Permission.objects.none()

    def get_all_permissions(self, user_obj, obj=None):
        if not user_obj.is_active or user_obj.is_anonymous or obj is not None:
            return set()
        if user_obj.is_superuser:
            return super().get_all_permissions(user_obj, obj)
        tenant = get_current_tenant()
        if tenant is None:
            return set()
        role = get_current_role(user_obj) or "*"     # "*": every role the person has here
        cache_name = f"_tenant_perm_cache_{tenant.pk}_{role}"
        if not hasattr(user_obj, cache_name):
            setattr(user_obj, cache_name, self._role_permissions(user_obj, tenant, role))
        return getattr(user_obj, cache_name)

    @staticmethod
    def _role_permissions(user, tenant, role):
        from .models import Membership, TenantRole

        membership = Membership.all_tenants.filter(user=user, tenant=tenant, is_active=True).first()
        if membership is None:
            return set()
        if role == "*":     # not the person working in a chosen role: all of their roles
            if membership.is_admin:
                return account_admin_permissions()
            perms = Permission.objects.filter(
                pk__in=TenantRole.all_tenants.filter(memberships=membership).values("permissions"))
            return {f"{p.content_type.app_label}.{p.codename}" for p in perms.select_related("content_type")}
        if role == ADMIN:
            return account_admin_permissions() if membership.is_admin else set()
        if role == EMPLOYEE or not role.isdigit():
            return set()
        role_obj = TenantRole.all_tenants.filter(pk=int(role), tenant=tenant, memberships=membership).first()
        if role_obj is None:
            return set()
        return {f"{p.content_type.app_label}.{p.codename}"
                for p in role_obj.permissions.select_related("content_type")}
