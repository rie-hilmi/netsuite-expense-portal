"""
NetSuite-style "account + role" choices.

A login can belong to several accounts, and have several roles in each. The user
works in one (account, role) pair at a time and can switch. Each pair is a
`Choice`; its `key` ("<tenant id>:<role key>") is what the session, the switch page
and the API's X-Role header use.
"""
from dataclasses import dataclass

from django.db import models
from django.utils.translation import gettext_lazy

ADMIN, EMPLOYEE = "admin", "employee"


@dataclass(frozen=True)
class Choice:
    tenant: object
    role_key: str          # ADMIN, EMPLOYEE or a TenantRole id (as text)
    role_name: str
    membership_id: int | None    # None: a platform superuser visiting the account

    @property
    def key(self) -> str:
        return f"{self.tenant.pk}:{self.role_key}"

    @property
    def label(self) -> str:
        return f"{self.tenant.name} – {self.role_name}"


def choices_for(user):
    """Every (account, role) the user may work in, accounts by name, administrator first."""
    from .context import no_tenant
    from .models import Membership

    if not user.is_authenticated:
        return []
    out = []
    from .models import TenantRole

    with no_tenant():   # all of the user's accounts, so the unscoped managers are used
        memberships = list(Membership.all_tenants.filter(user=user, is_active=True, tenant__is_active=True)
                           .select_related("tenant").order_by("tenant__name"))
        roles_by_membership = {}
        for role in TenantRole.all_tenants.filter(memberships__in=memberships).annotate(
                membership_id=models.F("memberships__id")):
            roles_by_membership.setdefault(role.membership_id, []).append(role)
        for m in memberships:
            if m.is_admin:
                out.append(Choice(m.tenant, ADMIN, gettext_lazy("Administrator"), m.pk))
            roles = sorted(roles_by_membership.get(m.pk, []), key=lambda r: r.name.lower())
            out += [Choice(m.tenant, str(r.pk), r.name, m.pk) for r in roles]
            if not m.is_admin and not roles:
                out.append(Choice(m.tenant, EMPLOYEE, gettext_lazy("Employee"), m.pk))
        if user.is_superuser:   # platform operators can open any account as its administrator
            from .models import Tenant

            admin_in = {c.tenant.pk for c in out if c.role_key == ADMIN}
            out += [Choice(t, ADMIN, "Administrator (platform)", None)
                    for t in Tenant.objects.filter(is_active=True).exclude(pk__in=admin_in)]
            out.sort(key=lambda c: c.tenant.name.lower())
    return out


def find(user, key, choices=None):
    return next((c for c in (choices if choices is not None else choices_for(user)) if c.key == key), None)


def default_choice(user, choices=None):
    """The last (account, role) the user worked in, else the first one."""
    from .models import Membership

    choices = choices if choices is not None else choices_for(user)
    if not choices:
        return None
    last = (Membership.all_tenants.filter(user=user, is_active=True, last_used_at__isnull=False)
            .order_by("-last_used_at").values_list("tenant_id", "last_role_key").first())
    if last:
        hit = find(user, f"{last[0]}:{last[1]}", choices)
        if hit:
            return hit
    return choices[0]


def remember(user, choice):
    from django.utils import timezone

    from .models import Membership

    if choice.membership_id is None:
        return
    Membership.all_tenants.filter(pk=choice.membership_id).update(
        last_role_key=choice.role_key, last_used_at=timezone.now())
