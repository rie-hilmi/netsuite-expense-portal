"""
The account (tenant) a piece of work runs for.

Every web request, API call, background job and management command activates
exactly one tenant; scoped models (see scoping.py) then only see that tenant's
rows. Outside a tenant, querying a scoped model raises NoActiveTenant, so a
forgotten filter fails loudly instead of leaking another account's data.
"""
from contextlib import contextmanager
from contextvars import ContextVar

_current = ContextVar("current_tenant", default=None)
# The role the signed-in person is working in (NetSuite-style: one active role at a time):
# (user id, role key). Role key: "admin" = account administrator, "employee" = no extra
# permissions, or a TenantRole id. It applies to that person only; anyone else (and
# everyone in background jobs) has the permissions of all their roles in the account.
_role = ContextVar("current_role", default=None)


class NoActiveTenant(RuntimeError):
    pass


def get_current_tenant():
    return _current.get()


def require_tenant():
    tenant = _current.get()
    if tenant is None:
        raise NoActiveTenant("No account is active. Wrap the code in tenant_context(tenant).")
    return tenant


def activate(tenant):
    """Set the active tenant; returns a token for deactivate(). Prefer tenant_context()."""
    return _current.set(tenant)


def deactivate(token):
    _current.reset(token)


def get_current_role(user=None):
    """The active role key, if `user` (default: whoever chose it) is the one working in it."""
    active = _role.get()
    if active is None:
        return None
    user_id, key = active
    if user is not None and getattr(user, "pk", None) != user_id:
        return None
    return key


def activate_role(user, role_key):
    return _role.set((user.pk, role_key))


def activate_time_zone(tenant):
    """Use the account's time zone (or the server default) for dates and times."""
    from django.utils import timezone

    if tenant is not None and getattr(tenant, "time_zone", ""):
        timezone.activate(tenant.time_zone)
    else:
        timezone.deactivate()


@contextmanager
def tenant_context(tenant, user=None, role=None):
    from django.utils import timezone

    previous_tz = timezone.get_current_timezone()
    token, role_token = _current.set(tenant), _role.set((user.pk, role) if user is not None and role else None)
    activate_time_zone(tenant)
    try:
        yield tenant
    finally:
        _role.reset(role_token)
        _current.reset(token)
        timezone.activate(previous_tz)


@contextmanager
def no_tenant():
    """Explicitly run outside any tenant (platform-level code)."""
    token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(token)
